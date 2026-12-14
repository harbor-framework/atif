"""Pure-fold Three-Phase Stream Consolidation Algorithm (``atif-e`` → ``atif``).

Transforms an append-only ATIF v2.x ``events`` stream into a consolidated, hydrated
:class:`~atif.v2.documents.AtifTrajectoriesDocument`:

- **Phase 1 (DAG linearization, dedup & path extraction):** Deduplicates repeated
  ``[trajectory_id, event_id]`` (and ``[session_id, event_id]`` for ``session`` events) with
  first-seen-wins semantics, validates event envelopes/payloads, accumulates off-``prev``
  ``{ session }`` and ``{ trajectory }`` metadata patches per entity, ignores disallowed
  ``event.branch`` pairings on ``action``/``session``/``trajectory`` payloads with a warning,
  resolves standalone ``branch`` aliases and unknown ``after_event_id`` fallbacks, routes late
  ``{ action }`` updates for displaced actions back to their owning displaced branch tip, and
  extracts an independent root-to-leaf event path for every trunk and displaced tip.
- **Phase 2 (Pure 3-state turn FSM & typed merge operators):** Independently folds each path
  through ``IDLE`` / ``GENERATING`` / ``OBSERVED`` using strict ``R2``–``R10`` precedence,
  deterministic typed merge operators (preserving unknown ``ATIF-v2.x`` ``model_extra`` fields
  and honoring explicit ``[]`` clear-patches), ``ContentPart`` folding with non-folding guards,
  sticky ``Action.errored`` (including implied ``errored=True`` when ``Action.error`` is set),
  ``ts_key`` verbatim timestamp selection, ``Step.metrics`` snapshot
  replacement, conditional ``event.response_id`` → ``Step.metrics.response_id`` propagation,
  faithful emission of trajectories/actions missing required ``name`` fields (with ``ERROR``
  findings, never fabricating names), and Delta vs. Self-Contained prefix trimming.
- **Phase 3 (Hydration & deterministic emission):** Delegates derived discriminators, lineage
  indices, compaction ranges, status, timestamps, left-fold metrics rollups, ``meta.manifest``
  projection, and zero-aliasing deep cloning to :func:`atif.hydration.hydrate`.

Memory & repeatability:
    :class:`StreamConsolidator` retains a deep-copied normalized event log (``O(events)``
    memory) because a later ``event.branch`` jump can retroactively move earlier events off the
    trunk. :meth:`StreamConsolidator.finalize` is completely pure, non-destructive, and
    repeatable without duplicating diagnostics or mutating internal state.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from atif._optional import require_pydantic
from atif.findings import Finding, Severity

require_pydantic("atif.consolidation")

from pydantic import BaseModel  # noqa: E402

from atif.hydration import (  # noqa: E402
    _CANONICAL_SEMANTIC_KEYS,
    _CONTENT_PART_PAYLOAD_KEYS,
    _KNOWN_CANONICAL_ACTION_TYPES,
    _deep_copy_model,
    _deep_copy_value,
    _hydrate_canonical_action,
    _hydrate_content_parts,
    _infer_content_part_type,
    _safe_ts_key,
    hydrate,
)
from atif.v2.canonical_actions import (  # noqa: E402
    CanonicalAction,
    CanonicalMcpProvenance,
    CanonicalMultiAction,
)
from atif.v2.documents import (  # noqa: E402
    AtifEventsDocument,
    AtifTrajectoriesDocument,
    TrajectoryWithSteps,
)
from atif.v2.models import (  # noqa: E402
    Action,
    ActionEvent,
    AgentMetadata,
    AgentMetadataPatch,
    ApprovalInfo,
    Citation,
    CompactionInfo,
    ContentPart,
    ContentPartEvent,
    DocumentMeta,
    EnvironmentDefinition,
    ErrorInfo,
    FinalMetrics,
    McpServerDefinition,
    ModelMetadata,
    Principal,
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
    TrajectoryPatch,
    VcsInfo,
)
from atif.v2.primitives import WireModel  # noqa: E402
from atif.v2.records import (  # noqa: E402
    AtifRecord,
    EventRecord,
    ExtensionRecord,
    MetaRecord,
    SessionRecord,
    UnknownRecord,
)

FindingCallback = Callable[[Finding], None]
_TurnState = Literal["IDLE", "GENERATING", "OBSERVED"]
_PayloadKind = Literal["session", "trajectory", "step", "action", "branch_only", "unknown_minor"]

_PAYLOAD_KEYS: tuple[Literal["session", "trajectory", "step", "action"], ...] = (
    "session",
    "trajectory",
    "step",
    "action",
)
_NEWER_V2_MINOR_RE = re.compile(r"^ATIF-v2\.([1-9][0-9]*)\Z", re.ASCII)
_PROVENANCE_KEYS: frozenset[str] = frozenset(
    {"original_trajectory_id", "original_trajectory_reason"}
)


def _min_ts(current: str | None, candidate: str | None) -> str | None:
    """Return the earlier RFC 3339 timestamp string verbatim (keeping ``current`` on ties)."""
    if candidate is None:
        return current
    if current is None:
        return candidate
    cur_ns = _safe_ts_key(current)
    cand_ns = _safe_ts_key(candidate)
    if cur_ns is None:
        return candidate
    if cand_ns is None:
        return current
    return candidate if cand_ns < cur_ns else current


def _max_ts(current: str | None, candidate: str | None) -> str | None:
    """Return the later RFC 3339 timestamp string verbatim (keeping ``current`` on ties)."""
    if candidate is None:
        return current
    if current is None:
        return candidate
    cur_ns = _safe_ts_key(current)
    cand_ns = _safe_ts_key(candidate)
    if cur_ns is None:
        return candidate
    if cand_ns is None:
        return current
    return candidate if cand_ns > cur_ns else current


def _strict_json_value_equal(left: Any, right: Any) -> bool:
    """Compare Python dict/list/scalar structures strictly (``bool`` distinct from ``int``)."""
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_strict_json_value_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_value_equal(a, b) for a, b in zip(left, right, strict=True))
    return bool(left == right)


def _steps_equal_ignoring_provenance(left: Step, right: Step) -> bool:
    """Compare two finalized ``Step`` models ignoring ``original_trajectory_*`` stamps."""
    left_dict = left.model_dump(mode="python", exclude_none=True)
    right_dict = right.model_dump(mode="python", exclude_none=True)
    for key in _PROVENANCE_KEYS:
        left_dict.pop(key, None)
        right_dict.pop(key, None)
    return _strict_json_value_equal(left_dict, right_dict)


# ---------------------------------------------------------------------------
# Typed Field-Merge Operators (preserving `model_extra` and `[]` clear patches)
# ---------------------------------------------------------------------------


def _set_extra(target: BaseModel, extras: dict[str, Any] | None) -> None:
    """Merge non-null unknown ``ATIF-v2.x`` ``model_extra`` entries (last non-null wins)."""
    if not extras:
        return
    dst_extra = target.__pydantic_extra__
    if dst_extra is None:
        dst_extra = {}
        object.__setattr__(target, "__pydantic_extra__", dst_extra)
    for key, value in extras.items():
        if value is not None:
            dst_extra[key] = _deep_copy_value(value)
            target.model_fields_set.add(key)


def _merge_scalars(target: BaseModel, incoming: BaseModel, fields: Sequence[str]) -> None:
    """Replace each scalar or opaque JSON object field when incoming is non-null."""
    for name in fields:
        val = getattr(incoming, name)
        if val is not None:
            setattr(target, name, _deep_copy_value(val))
            target.model_fields_set.add(name)


def _merge_unkeyed_lists(target: BaseModel, incoming: BaseModel, fields: Sequence[str]) -> None:
    """Replace unkeyed ``default_factory=list`` fields when explicitly present in incoming.

    Explicit ``[]`` clear-patches clear the target list and discard ``name`` from
    ``target.model_fields_set`` so consolidated output omits empty optional arrays.
    """
    for name in fields:
        if name not in incoming.model_fields_set:
            continue
        inc_list = getattr(incoming, name)
        if inc_list is None:
            continue
        if len(inc_list) == 0:
            setattr(target, name, [])
            target.model_fields_set.discard(name)
        else:
            setattr(target, name, [_deep_copy_value(item) for item in inc_list])
            target.model_fields_set.add(name)


def _merge_keyed_maps(target: BaseModel, incoming: BaseModel, fields: Sequence[str]) -> None:
    """Top-level key replace for ``extensions`` and ``truncated_fields`` maps."""
    for name in fields:
        inc_map = getattr(incoming, name)
        if inc_map is None:
            continue
        cur_map = getattr(target, name)
        if cur_map is None:
            setattr(target, name, {k: _deep_copy_value(v) for k, v in inc_map.items()})
        else:
            for k, v in inc_map.items():
                cur_map[k] = _deep_copy_value(v)
        target.model_fields_set.add(name)


def _merge_substruct[T: WireModel](
    target: BaseModel,
    incoming: BaseModel,
    field_name: str,
    merger: Callable[[T, T], None],
) -> None:
    """Field-merge an optional nested typed sub-struct when present on ``incoming``."""
    inc_val: T | None = getattr(incoming, field_name)
    if inc_val is None:
        return
    cur_val: T | None = getattr(target, field_name)
    if cur_val is None:
        setattr(target, field_name, _deep_copy_model(inc_val))
    else:
        merger(cur_val, inc_val)
    target.model_fields_set.add(field_name)


def _merge_keyed_definitions[T: WireModel](
    target: BaseModel,
    incoming: BaseModel,
    field_name: str,
    item_merger: Callable[[T, T], None],
) -> None:
    """Upsert keyed ``*Definition[]`` catalog arrays by ``name`` (or replace if unnamed/empty)."""
    if field_name not in incoming.model_fields_set:
        return
    inc_list: list[T] | None = getattr(incoming, field_name)
    if inc_list is None:
        return
    if len(inc_list) == 0:
        setattr(target, field_name, [])
        target.model_fields_set.discard(field_name)
        return
    if any(getattr(item, "name", None) is None for item in inc_list):
        setattr(target, field_name, [_deep_copy_model(item) for item in inc_list])
        target.model_fields_set.add(field_name)
        return

    cur_list: list[T] = list(getattr(target, field_name))
    for inc_item in inc_list:
        inc_name = getattr(inc_item, "name", None)
        matched: T | None = None
        for existing in cur_list:
            if getattr(existing, "name", None) == inc_name:
                matched = existing
                break
        if matched is not None:
            item_merger(matched, inc_item)
        else:
            cur_list.append(_deep_copy_model(inc_item))
    setattr(target, field_name, cur_list)
    target.model_fields_set.add(field_name)


def _merge_model_metadata(target: ModelMetadata, incoming: ModelMetadata) -> None:
    _merge_scalars(
        target,
        incoming,
        (
            "name",
            "provider",
            "version",
            "reasoning_effort",
            "reasoning_budget",
            "context_window_tokens",
            "parameters",
            "identifier",
        ),
    )
    _merge_unkeyed_lists(target, incoming, ("supported_modalities",))
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_skill_definition(target: SkillDefinition, incoming: SkillDefinition) -> None:
    _merge_scalars(
        target,
        incoming,
        ("name", "description", "version", "uri", "identifier", "type", "source"),
    )
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_mcp_server_definition(
    target: McpServerDefinition, incoming: McpServerDefinition
) -> None:
    _merge_scalars(
        target,
        incoming,
        ("name", "transport", "uri", "command", "version", "identifier"),
    )
    _merge_unkeyed_lists(target, incoming, ("args", "tools"))
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_subagent_definition(target: SubagentDefinition, incoming: SubagentDefinition) -> None:
    _merge_scalars(
        target,
        incoming,
        ("name", "description", "model_name", "system_instructions", "identifier"),
    )
    _merge_unkeyed_lists(target, incoming, ("allowed_tools",))
    _merge_keyed_maps(target, incoming, ("truncated_fields", "extensions"))
    _set_extra(target, incoming.model_extra)


def _merge_tool_definition(target: ToolDefinition, incoming: ToolDefinition) -> None:
    _merge_scalars(
        target,
        incoming,
        (
            "name",
            "title",
            "description",
            "input_schema",
            "output_schema",
            "annotations",
            "executor",
            "mcp_server",
            "identifier",
        ),
    )
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_sandbox_config(target: SandboxConfig, incoming: SandboxConfig) -> None:
    _merge_scalars(
        target,
        incoming,
        ("type", "image", "network_restricted", "filesystem_restricted", "approval_mode"),
    )
    _merge_unkeyed_lists(target, incoming, ("writable_roots",))
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_vcs_info(target: VcsInfo, incoming: VcsInfo) -> None:
    _merge_scalars(
        target,
        incoming,
        ("system", "repo_uri", "root_dir", "branch", "commit", "dirty", "diff"),
    )
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_environment_definition(
    target: EnvironmentDefinition, incoming: EnvironmentDefinition
) -> None:
    _merge_scalars(
        target,
        incoming,
        ("name", "os", "os_version", "arch", "cwd", "shell", "identifier"),
    )
    _merge_substruct(target, incoming, "sandbox", _merge_sandbox_config)
    _merge_substruct(target, incoming, "vcs", _merge_vcs_info)
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_approval_info(target: ApprovalInfo, incoming: ApprovalInfo) -> None:
    _merge_scalars(
        target,
        incoming,
        ("decision", "authority", "reason", "reviewer", "decision_time"),
    )
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_compaction_info(target: CompactionInfo, incoming: CompactionInfo) -> None:
    _merge_scalars(
        target,
        incoming,
        (
            "trigger",
            "boundary",
            "event_id_start",
            "event_id_end",
            "step_id_start",
            "step_id_end",
            "summary",
            "tokens_before",
            "tokens_after",
            "compaction_trajectory_id",
        ),
    )
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_step_metrics(target: StepMetrics, incoming: StepMetrics) -> None:
    """Snapshot-replace non-null scalar fields and explicit list fields on ``StepMetrics``."""
    _merge_scalars(
        target,
        incoming,
        (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
            "cost_usd",
            "cost_source",
            "retry_count",
            "time_to_first_token_ms",
            "duration_ms",
            "response_id",
        ),
    )
    _merge_unkeyed_lists(
        target,
        incoming,
        ("prompt_token_ids", "completion_token_ids", "logprobs", "granular"),
    )
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_final_metrics(target: FinalMetrics, incoming: FinalMetrics) -> None:
    _merge_scalars(
        target,
        incoming,
        (
            "total_input_tokens",
            "total_output_tokens",
            "total_cache_read_tokens",
            "total_cache_write_tokens",
            "total_reasoning_tokens",
            "total_cost_usd",
            "cost_source",
            "total_steps",
            "total_llm_calls",
            "total_duration_ms",
        ),
    )
    _merge_unkeyed_lists(target, incoming, ("granular",))
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_agent_patch(target: AgentMetadataPatch, incoming: AgentMetadataPatch) -> None:
    _merge_scalars(
        target,
        incoming,
        ("name", "version", "role", "identifier", "system_instructions"),
    )
    _merge_substruct(target, incoming, "model", _merge_model_metadata)
    _merge_keyed_definitions(target, incoming, "skills", _merge_skill_definition)
    _merge_keyed_definitions(target, incoming, "mcp_servers", _merge_mcp_server_definition)
    _merge_keyed_definitions(target, incoming, "subagents", _merge_subagent_definition)
    _merge_keyed_definitions(target, incoming, "tools", _merge_tool_definition)
    _merge_keyed_maps(target, incoming, ("truncated_fields", "extensions"))
    _set_extra(target, incoming.model_extra)


def _merge_principal(target: Principal, incoming: Principal) -> None:
    _merge_scalars(target, incoming, ("identifier",))
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_error_info(target: ErrorInfo, incoming: ErrorInfo) -> None:
    _merge_scalars(target, incoming, ("code", "message"))
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_session_patch(target: Session, incoming: SessionPatch) -> None:
    _merge_scalars(target, incoming, ("title",))
    _merge_substruct(target, incoming, "principal", _merge_principal)
    _merge_unkeyed_lists(target, incoming, ("tags",))
    _merge_substruct(target, incoming, "final_metrics", _merge_final_metrics)
    _merge_keyed_maps(target, incoming, ("extensions",))
    _set_extra(target, incoming.model_extra)


def _merge_trajectory_patch(target: TrajectoryPatch, incoming: TrajectoryPatch) -> None:
    _merge_scalars(
        target,
        incoming,
        (
            "parent_trajectory_id",
            "parent_reason",
            "parent_event_id",
            "parent_action_id",
            "parent_steps_excluded",
            "version",
            "title",
            "status",
            "notes",
        ),
    )
    _merge_substruct(target, incoming, "principal", _merge_principal)
    _merge_substruct(target, incoming, "error", _merge_error_info)
    _merge_substruct(target, incoming, "agent", _merge_agent_patch)
    _merge_keyed_definitions(target, incoming, "environments", _merge_environment_definition)
    _merge_substruct(target, incoming, "final_metrics", _merge_final_metrics)
    _merge_unkeyed_lists(target, incoming, ("tags",))
    _merge_keyed_maps(target, incoming, ("truncated_fields", "extensions"))
    _set_extra(target, incoming.model_extra)


def _base_metadata_patch(full_patch: TrajectoryPatch) -> TrajectoryPatch:
    """Return a copy of ``full_patch`` with trunk-only lineage and outcome fields cleared."""
    copy = _deep_copy_model(full_patch)
    for trunk_only in (
        "parent_trajectory_id",
        "parent_reason",
        "parent_event_id",
        "parent_action_id",
        "parent_steps_excluded",
        "status",
        "error",
        "final_metrics",
    ):
        setattr(copy, trunk_only, None)
        copy.model_fields_set.discard(trunk_only)
    return copy


def _merge_mcp_provenance(target: CanonicalMcpProvenance, incoming: CanonicalMcpProvenance) -> None:
    _merge_scalars(target, incoming, ("server_name", "server_identifier", "tool_name"))
    _set_extra(target, incoming.model_extra)


def _merge_canonical_variant_struct(target: WireModel, incoming: WireModel) -> None:
    """Field-merge two matching-variant non-``multi`` ``Canonical*`` sub-structs."""
    default_lists = type(target)._default_list_fields
    for field_name in type(target).model_fields:
        if field_name in default_lists:
            _merge_unkeyed_lists(target, incoming, (field_name,))
            continue
        inc_val = getattr(incoming, field_name)
        if inc_val is None:
            continue
        cur_val = getattr(target, field_name)
        if isinstance(inc_val, ModelMetadata) and isinstance(cur_val, ModelMetadata):
            _merge_model_metadata(cur_val, inc_val)
        elif isinstance(inc_val, FinalMetrics) and isinstance(cur_val, FinalMetrics):
            _merge_final_metrics(cur_val, inc_val)
        elif isinstance(inc_val, WireModel) and type(cur_val) is type(inc_val):
            _merge_canonical_variant_struct(cur_val, inc_val)
        else:
            setattr(target, field_name, _deep_copy_value(inc_val))
        target.model_fields_set.add(field_name)
    _set_extra(target, incoming.model_extra)


def _merge_canonical_action(target: CanonicalAction, incoming: CanonicalAction) -> None:
    """Merge ``incoming`` into ``target`` per ATIF v2.0 Phase 2 typed merge semantics.

    ``CanonicalMultiAction.actions`` is treated as an ordinary unkeyed array: when
    ``incoming.multi.actions`` is non-null (including ``[]``), it replaces
    ``target.multi.actions`` completely; when omitted (``None``), existing nested actions
    are preserved untouched.
    """
    _merge_scalars(target, incoming, ("reason",))
    _merge_substruct(target, incoming, "mcp", _merge_mcp_provenance)
    _merge_keyed_maps(target, incoming, ("extensions",))

    inc_variants = [key for key in _CANONICAL_SEMANTIC_KEYS if getattr(incoming, key) is not None]
    cur_variants = [key for key in _CANONICAL_SEMANTIC_KEYS if getattr(target, key) is not None]

    if len(inc_variants) == 1:
        inc_key = inc_variants[0]
        inc_variant = getattr(incoming, inc_key)
        if cur_variants == [inc_key]:
            cur_variant = getattr(target, inc_key)
            if inc_key == "multi":
                assert isinstance(cur_variant, CanonicalMultiAction)
                assert isinstance(inc_variant, CanonicalMultiAction)
                if inc_variant.actions is not None:
                    cur_variant.actions = [_deep_copy_model(item) for item in inc_variant.actions]
                    cur_variant.model_fields_set.add("actions")
                _set_extra(cur_variant, inc_variant.model_extra)
            else:
                _merge_canonical_variant_struct(cur_variant, inc_variant)
            if incoming.type is not None:
                target.type = incoming.type
                target.model_fields_set.add("type")
        else:
            for old_key in cur_variants:
                setattr(target, old_key, None)
                target.model_fields_set.discard(old_key)
            setattr(target, inc_key, _deep_copy_model(inc_variant))
            target.model_fields_set.add(inc_key)
            if incoming.type is not None:
                target.type = incoming.type
                target.model_fields_set.add("type")
            else:
                target.type = None
                target.model_fields_set.discard("type")
    elif len(inc_variants) > 1:
        for old_key in cur_variants:
            setattr(target, old_key, None)
            target.model_fields_set.discard(old_key)
        for inc_key in inc_variants:
            setattr(target, inc_key, _deep_copy_model(getattr(incoming, inc_key)))
            target.model_fields_set.add(inc_key)
        if incoming.type is not None:
            target.type = incoming.type
            target.model_fields_set.add("type")
        else:
            target.type = None
            target.model_fields_set.discard("type")
    else:
        if incoming.type is not None:
            if incoming.type not in _KNOWN_CANONICAL_ACTION_TYPES and incoming.model_extra:
                for old_key in cur_variants:
                    setattr(target, old_key, None)
                    target.model_fields_set.discard(old_key)
                target.type = incoming.type
                target.model_fields_set.add("type")
            elif not cur_variants:
                target.type = incoming.type
                target.model_fields_set.add("type")

    _set_extra(target, incoming.model_extra)


# ---------------------------------------------------------------------------
# ContentPart Conversion & Folding (with Non-Folding Guards)
# ---------------------------------------------------------------------------


def _event_part_to_consolidated(part: ContentPartEvent) -> ContentPart:
    """Convert a ``ContentPartEvent`` into an unaliased consolidated ``ContentPart``."""
    kwargs: dict[str, Any] = {}
    fields_set: set[str] = set()
    for name in ContentPart.model_fields:
        if name == "type":
            continue
        val = getattr(part, name)
        if val is not None:
            kwargs[name] = _deep_copy_value(val)
            fields_set.add(name)

    if part.type is not None:
        kwargs["type"] = part.type
        fields_set.add("type")
    else:
        kwargs["type"] = cast(Any, None)

    converted = ContentPart.model_construct(_fields_set=fields_set, **kwargs)
    _set_extra(converted, part.model_extra)
    inferred = _infer_content_part_type(converted)
    if inferred is not None:
        converted.type = inferred
        converted.model_fields_set.add("type")
    return converted


def _is_fold_eligible(part: ContentPart) -> bool:
    """Return ``True`` when ``part`` has no ``truncated_fields``, ``extensions``, or extras."""
    return not part.truncated_fields and not part.extensions and not part.model_extra


def _single_payload_key(part: ContentPart) -> str | None:
    present = [k for k in _CONTENT_PART_PAYLOAD_KEYS if getattr(part, k) is not None]
    return present[0] if len(present) == 1 else None


def _append_content_part(target: list[ContentPart], incoming: ContentPartEvent) -> None:
    """Append ``incoming`` to ``target``, folding eligible adjacent text/reasoning blocks."""
    nxt = _event_part_to_consolidated(incoming)
    if target:
        prev = target[-1]
        if _is_fold_eligible(prev) and _is_fold_eligible(nxt):
            prev_key = _single_payload_key(prev)
            nxt_key = _single_payload_key(nxt)
            if (
                prev_key == "text"
                and nxt_key == "text"
                and prev.type in (None, "text")
                and nxt.type in (None, "text")
                and prev.text is not None
                and nxt.text is not None
            ):
                prev.text += nxt.text
                return
            if (
                prev_key == "reasoning"
                and nxt_key == "reasoning"
                and prev.type in (None, "reasoning")
                and nxt.type in (None, "reasoning")
                and prev.reasoning is not None
                and nxt.reasoning is not None
                and not prev.reasoning.model_extra
                and not nxt.reasoning.model_extra
                and prev.reasoning.text is not None
                and nxt.reasoning.text is not None
                and prev.reasoning.signature is None
                and nxt.reasoning.signature is None
                and bool(prev.reasoning.summarized) == bool(nxt.reasoning.summarized)
            ):
                prev.reasoning.text += nxt.reasoning.text
                return
    target.append(nxt)


# ---------------------------------------------------------------------------
# Phase 1 & Phase 2 Internal Structures
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _NormalizedEvent:
    line: int
    record: EventRecord
    payload_kind: _PayloadKind
    has_effective_branch: bool


@dataclass(slots=True)
class _TrajectoryDag:
    trajectory_id: str
    first_seen_rank: int
    session_id: str | None = None
    head: str | None = None
    nodes: dict[str, _NormalizedEvent] = field(default_factory=dict)
    prev: dict[str, str | None] = field(default_factory=dict)
    aliases: dict[str, str | None] = field(default_factory=dict)
    non_step_anchors: dict[str, str | None] = field(default_factory=dict)
    seen_event_ids: set[str] = field(default_factory=set)
    displaced_tips: list[tuple[str, str | None]] = field(default_factory=list)
    trajectory_patch: TrajectoryPatch = field(default_factory=TrajectoryPatch)
    pre_step_header_event_ids: set[str] = field(default_factory=set)
    has_execution_event: bool = False
    trajectory_event_timestamps: list[str] = field(default_factory=list)
    action_decl_event: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _ActionDraft:
    action_id: str
    event_ids: list[str] = field(default_factory=list)
    data: ActionEvent = field(default_factory=lambda: ActionEvent(action_id=""))
    output: list[ContentPart] = field(default_factory=list)


@dataclass(slots=True)
class _StepDraft:
    opening_event_id: str
    source: str
    event_ids: list[str] = field(default_factory=list)
    response_id: str | None = None
    original_trajectory_id: str | None = None
    original_trajectory_reason: str | None = None
    agent_name: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    model: ModelMetadata | None = None
    compaction: CompactionInfo | None = None
    content: list[ContentPart] = field(default_factory=list)
    actions: list[_ActionDraft] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    error: ErrorInfo | None = None
    stop_reason: str | None = None
    metrics: StepMetrics | None = None
    truncated_fields: dict[str, Any] | None = None
    extensions: dict[str, dict[str, Any]] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class _FoldState:
    """Mutable turn-FSM state with copy-on-write sharing of pre-fork ``_StepDraft``s."""

    turn_state: _TurnState = "IDLE"
    steps: list[_StepDraft] = field(default_factory=list)
    current_step_idx: int | None = None
    actions_by_id: dict[str, int] = field(default_factory=dict)
    steps_by_response_id: dict[str, int] = field(default_factory=dict)
    header_event_ids: set[str] = field(default_factory=set)
    event_timestamps: list[str] = field(default_factory=list)
    shared_step_count: int = 0
    cloned_steps: set[int] = field(default_factory=set)
    touched_step_indices: set[int] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _FoldCheckpoint:
    """Immutable fork-node checkpoint enabling O(suffix) branch folding with zero aliasing."""

    turn_state: _TurnState
    steps: tuple[_StepDraft, ...]
    current_step_idx: int | None
    actions_by_id: dict[str, int]
    steps_by_response_id: dict[str, int]
    header_event_ids: frozenset[str]
    event_timestamps: tuple[str, ...]


def _clone_action_draft(src: _ActionDraft) -> _ActionDraft:
    return _ActionDraft(
        action_id=src.action_id,
        event_ids=list(src.event_ids),
        data=_deep_copy_model(src.data),
        output=[_deep_copy_model(part) for part in src.output],
    )


def _clone_step_draft(src: _StepDraft) -> _StepDraft:
    return _StepDraft(
        opening_event_id=src.opening_event_id,
        source=src.source,
        event_ids=list(src.event_ids),
        response_id=src.response_id,
        original_trajectory_id=src.original_trajectory_id,
        original_trajectory_reason=src.original_trajectory_reason,
        agent_name=src.agent_name,
        start_time=src.start_time,
        end_time=src.end_time,
        model=_deep_copy_model(src.model) if src.model is not None else None,
        compaction=_deep_copy_model(src.compaction) if src.compaction is not None else None,
        content=[_deep_copy_model(part) for part in src.content],
        actions=[_clone_action_draft(act) for act in src.actions],
        citations=[_deep_copy_model(c) for c in src.citations],
        error=_deep_copy_model(src.error) if src.error is not None else None,
        stop_reason=src.stop_reason,
        metrics=_deep_copy_model(src.metrics) if src.metrics is not None else None,
        truncated_fields=(
            {k: _deep_copy_value(v) for k, v in src.truncated_fields.items()}
            if src.truncated_fields is not None
            else None
        ),
        extensions=(
            {k: _deep_copy_value(v) for k, v in src.extensions.items()}
            if src.extensions is not None
            else None
        ),
        extra={k: _deep_copy_value(v) for k, v in src.extra.items()},
    )


def _ensure_mutable_step(fs: _FoldState, idx: int) -> _StepDraft:
    """Copy-on-write clone ``fs.steps[idx]`` before mutating a checkpoint-shared step."""
    if idx < fs.shared_step_count and idx not in fs.cloned_steps:
        fs.steps[idx] = _clone_step_draft(fs.steps[idx])
        fs.cloned_steps.add(idx)
    return fs.steps[idx]


def _find_action_in_step(draft: _StepDraft, action_id: str) -> _ActionDraft | None:
    for candidate in draft.actions:
        if candidate.action_id == action_id:
            return candidate
    return None


def _snapshot_fold_state(fs: _FoldState) -> _FoldCheckpoint:
    """Freeze all current ``_StepDraft``s as CoW-shared and return an immutable checkpoint."""
    fs.shared_step_count = len(fs.steps)
    fs.cloned_steps.clear()
    return _FoldCheckpoint(
        turn_state=fs.turn_state,
        steps=tuple(fs.steps),
        current_step_idx=fs.current_step_idx,
        actions_by_id=dict(fs.actions_by_id),
        steps_by_response_id=dict(fs.steps_by_response_id),
        header_event_ids=frozenset(fs.header_event_ids),
        event_timestamps=tuple(fs.event_timestamps),
    )


def _fork_fold_state(cp: _FoldCheckpoint) -> _FoldState:
    """Initialize a fresh child :class:`_FoldState` starting from fork checkpoint ``cp``."""
    return _FoldState(
        turn_state=cp.turn_state,
        steps=list(cp.steps),
        current_step_idx=cp.current_step_idx,
        actions_by_id=dict(cp.actions_by_id),
        steps_by_response_id=dict(cp.steps_by_response_id),
        header_event_ids=set(cp.header_event_ids),
        event_timestamps=list(cp.event_timestamps),
        shared_step_count=len(cp.steps),
        cloned_steps=set(),
        touched_step_indices=set(),
    )


def _merge_action_draft(
    draft: _ActionDraft,
    incoming: ActionEvent,
    *,
    event_id: str,
    event_timestamp: str,
    is_r2: bool,
    is_standalone: bool,
) -> bool:
    """Merge ``incoming`` into ``draft``. Returns ``True`` if ``draft.end_time`` may advance."""
    if not draft.event_ids or draft.event_ids[-1] != event_id:
        draft.event_ids.append(event_id)

    _merge_scalars(
        draft.data,
        incoming,
        (
            "type",
            "parent_action_id",
            "executor",
            "environment_name",
            "task_id",
            "task_detached",
            "name",
            "uri",
            "arguments",
            "start_time",
        ),
    )

    # Sticky `errored`: once True, never cleared back to False by a later event.
    # Presence of `incoming.error` implies sticky `errored = True`.
    if incoming.errored is True or incoming.error is not None:
        draft.data.errored = True
        draft.data.model_fields_set.add("errored")
    elif incoming.errored is False and draft.data.errored is not True:
        draft.data.errored = False
        draft.data.model_fields_set.add("errored")

    _merge_substruct(draft.data, incoming, "error", _merge_error_info)
    _merge_substruct(draft.data, incoming, "approval", _merge_approval_info)
    _merge_substruct(draft.data, incoming, "canonical", _merge_canonical_action)
    _merge_substruct(draft.data, incoming, "model", _merge_model_metadata)
    _merge_substruct(draft.data, incoming, "metrics", _merge_step_metrics)
    _merge_keyed_maps(draft.data, incoming, ("truncated_fields", "extensions"))
    _set_extra(draft.data, incoming.model_extra)

    has_output_update = len(incoming.output) > 0
    for part in incoming.output:
        _append_content_part(draft.output, part)

    if is_r2 or is_standalone:
        if incoming.end_time is not None or has_output_update:
            incoming_end = incoming.end_time if incoming.end_time is not None else event_timestamp
            draft.data.end_time = _max_ts(draft.data.end_time, incoming_end)
            if draft.data.end_time is not None:
                draft.data.model_fields_set.add("end_time")
            return True
        return False

    if incoming.end_time is not None:
        draft.data.end_time = _max_ts(draft.data.end_time, incoming.end_time)
        if draft.data.end_time is not None:
            draft.data.model_fields_set.add("end_time")
        return True
    return False


def _is_r9_late_metrics_or_stop(step_ev: StepEvent) -> bool:
    """Return ``True`` when an ``agent`` ``StepEvent`` has ONLY ``metrics`` / ``stop_reason``."""
    if step_ev.source != "agent":
        return False
    if step_ev.metrics is None and step_ev.stop_reason is None:
        return False
    return (
        not step_ev.content
        and not step_ev.actions
        and not step_ev.citations
        and step_ev.agent_name is None
        and step_ev.model is None
        and step_ev.compaction is None
        and step_ev.error is None
        and step_ev.truncated_fields is None
        and step_ev.extensions is None
        and step_ev.original_trajectory_id is None
        and step_ev.original_trajectory_reason is None
        and step_ev.start_time is None
        and step_ev.end_time is None
        and not step_ev.model_extra
    )


def _is_empty_agent_step_event(step_ev: StepEvent) -> bool:
    """Return ``True`` when an ``agent`` ``StepEvent`` carries no turn payload at all."""
    return (
        step_ev.metrics is None
        and step_ev.stop_reason is None
        and not step_ev.content
        and not step_ev.actions
        and not step_ev.citations
        and step_ev.agent_name is None
        and step_ev.model is None
        and step_ev.compaction is None
        and step_ev.error is None
        and step_ev.truncated_fields is None
        and step_ev.extensions is None
        and step_ev.original_trajectory_id is None
        and step_ev.original_trajectory_reason is None
        and step_ev.start_time is None
        and step_ev.end_time is None
        and not step_ev.model_extra
    )


def _should_coalesce_system_compaction(prev_step: _StepDraft, incoming: StepEvent) -> bool:
    """Coalesce a ``system`` compaction boundary with an immediate summary-only follow-up.

    Two consecutive boundary events (e.g. ``truncate`` covering ``e1..e1`` followed by
    ``truncate`` covering ``e2..e2``) are never merged so neither compaction range is lost.
    """
    if prev_step.source != "system" or prev_step.compaction is None:
        return False
    if incoming.source != "system" or incoming.compaction is None:
        return False
    prev_comp = prev_step.compaction
    inc_comp = incoming.compaction
    if prev_comp.summary is not None or inc_comp.summary is None:
        return False
    if (
        inc_comp.event_id_start is not None
        or inc_comp.event_id_end is not None
        or inc_comp.step_id_start is not None
        or inc_comp.step_id_end is not None
    ):
        return False
    return not (
        inc_comp.boundary is not None
        and prev_comp.boundary is not None
        and inc_comp.boundary != prev_comp.boundary
    )


def _merge_step_event_into_draft(
    draft: _StepDraft,
    step_idx: int,
    step_ev: StepEvent,
    *,
    event_id: str,
    event_timestamp: str,
    response_id: str | None,
    is_opening: bool,
    actions_by_id: dict[str, int],
    steps_by_response_id: dict[str, int],
) -> None:
    draft.event_ids.append(event_id)

    if response_id is not None:
        if draft.response_id is None:
            draft.response_id = response_id
        steps_by_response_id.setdefault(response_id, step_idx)

    if step_ev.original_trajectory_id is not None:
        draft.original_trajectory_id = step_ev.original_trajectory_id
    if step_ev.original_trajectory_reason is not None:
        draft.original_trajectory_reason = step_ev.original_trajectory_reason
    if step_ev.agent_name is not None:
        draft.agent_name = step_ev.agent_name
    if step_ev.error is not None:
        if draft.error is None:
            draft.error = _deep_copy_model(step_ev.error)
        else:
            _merge_error_info(draft.error, step_ev.error)
    if step_ev.stop_reason is not None:
        draft.stop_reason = step_ev.stop_reason

    if is_opening:
        draft.start_time = step_ev.start_time if step_ev.start_time is not None else event_timestamp
    elif step_ev.start_time is not None:
        draft.start_time = _min_ts(draft.start_time, step_ev.start_time)

    incoming_end = step_ev.end_time if step_ev.end_time is not None else event_timestamp
    draft.end_time = _max_ts(draft.end_time, incoming_end)

    if step_ev.model is not None:
        if draft.model is None:
            draft.model = _deep_copy_model(step_ev.model)
        else:
            _merge_model_metadata(draft.model, step_ev.model)

    if step_ev.compaction is not None:
        if draft.compaction is None:
            draft.compaction = _deep_copy_model(step_ev.compaction)
        else:
            _merge_compaction_info(draft.compaction, step_ev.compaction)

    for part in step_ev.content:
        _append_content_part(draft.content, part)

    for inc_action in step_ev.actions:
        existing_in_step = _find_action_in_step(draft, inc_action.action_id)
        if existing_in_step is None:
            action_draft = _ActionDraft(
                action_id=inc_action.action_id,
                data=ActionEvent(action_id=inc_action.action_id),
            )
            draft.actions.append(action_draft)
            actions_by_id[inc_action.action_id] = step_idx
        else:
            action_draft = existing_in_step
        _merge_action_draft(
            action_draft,
            inc_action,
            event_id=event_id,
            event_timestamp=event_timestamp,
            is_r2=False,
            is_standalone=False,
        )
        if action_draft.data.end_time is not None:
            draft.end_time = _max_ts(draft.end_time, action_draft.data.end_time)

    for citation in step_ev.citations:
        draft.citations.append(_deep_copy_model(citation))

    if step_ev.metrics is not None:
        if draft.metrics is None:
            draft.metrics = _deep_copy_model(step_ev.metrics)
        else:
            _merge_step_metrics(draft.metrics, step_ev.metrics)

    if step_ev.truncated_fields is not None:
        if draft.truncated_fields is None:
            draft.truncated_fields = {
                k: _deep_copy_value(v) for k, v in step_ev.truncated_fields.items()
            }
        else:
            for k, v in step_ev.truncated_fields.items():
                draft.truncated_fields[k] = _deep_copy_value(v)

    if step_ev.extensions is not None:
        if draft.extensions is None:
            draft.extensions = {k: _deep_copy_value(v) for k, v in step_ev.extensions.items()}
        else:
            for k, v in step_ev.extensions.items():
                draft.extensions[k] = _deep_copy_value(v)

    if step_ev.model_extra:
        for k, v in step_ev.model_extra.items():
            if v is not None:
                draft.extra[k] = _deep_copy_value(v)


def _merge_standalone_action_into_draft(
    draft: _StepDraft,
    step_idx: int,
    action_ev: ActionEvent,
    *,
    event_id: str,
    event_timestamp: str,
    response_id: str | None,
    is_opening: bool,
    actions_by_id: dict[str, int],
    steps_by_response_id: dict[str, int],
) -> None:
    draft.event_ids.append(event_id)

    if response_id is not None:
        if draft.response_id is None:
            draft.response_id = response_id
        steps_by_response_id.setdefault(response_id, step_idx)

    if is_opening:
        draft.start_time = event_timestamp
    draft.end_time = _max_ts(draft.end_time, event_timestamp)

    if not any(part.action_id == action_ev.action_id for part in draft.content):
        draft.content.append(ContentPart(type="action", action_id=action_ev.action_id))

    action_draft = _ActionDraft(
        action_id=action_ev.action_id,
        data=ActionEvent(action_id=action_ev.action_id),
    )
    draft.actions.append(action_draft)
    actions_by_id[action_ev.action_id] = step_idx

    advanced = _merge_action_draft(
        action_draft,
        action_ev,
        event_id=event_id,
        event_timestamp=event_timestamp,
        is_r2=False,
        is_standalone=True,
    )
    if advanced and action_draft.data.end_time is not None:
        draft.end_time = _max_ts(draft.end_time, action_draft.data.end_time)


def _fold_single_event(
    fs: _FoldState,
    norm: _NormalizedEvent,
    *,
    in_suffix: bool,
) -> None:
    """Apply one normalized event to ``fs`` under strict ``R2``–``R10`` turn-FSM precedence."""
    ev = norm.record.event
    event_id = ev.event_id
    ts = ev.timestamp
    resp_id = ev.response_id
    fs.event_timestamps.append(ts)

    if norm.payload_kind == "unknown_minor":
        if not fs.steps:
            fs.header_event_ids.add(event_id)
        return

    # R2: { action } whose action_id is already in actions_by_id
    if norm.payload_kind == "action":
        assert ev.action is not None
        owner_idx = fs.actions_by_id.get(ev.action.action_id)
        if owner_idx is not None:
            owner_step = _ensure_mutable_step(fs, owner_idx)
            target_action = _find_action_in_step(owner_step, ev.action.action_id)
            assert target_action is not None
            advanced = _merge_action_draft(
                target_action,
                ev.action,
                event_id=event_id,
                event_timestamp=ts,
                is_r2=True,
                is_standalone=False,
            )
            if advanced and target_action.data.end_time is not None:
                owner_step.end_time = _max_ts(owner_step.end_time, target_action.data.end_time)
            if in_suffix:
                fs.touched_step_indices.add(owner_idx)
            if owner_idx == fs.current_step_idx:
                fs.turn_state = "OBSERVED"
            return

    # R3 / R4: { step } with source in ("user", "system")
    if norm.payload_kind == "step":
        assert ev.step is not None
        if ev.step.source in ("user", "system"):
            if fs.turn_state in ("GENERATING", "OBSERVED"):
                fs.current_step_idx = None
                fs.turn_state = "IDLE"
            if fs.steps and _should_coalesce_system_compaction(fs.steps[-1], ev.step):
                target_idx = len(fs.steps) - 1
                target = _ensure_mutable_step(fs, target_idx)
                _merge_step_event_into_draft(
                    target,
                    target_idx,
                    ev.step,
                    event_id=event_id,
                    event_timestamp=ts,
                    response_id=resp_id,
                    is_opening=False,
                    actions_by_id=fs.actions_by_id,
                    steps_by_response_id=fs.steps_by_response_id,
                )
                if in_suffix:
                    fs.touched_step_indices.add(target_idx)
            else:
                new_idx = len(fs.steps)
                new_step = _StepDraft(opening_event_id=event_id, source=ev.step.source)
                _merge_step_event_into_draft(
                    new_step,
                    new_idx,
                    ev.step,
                    event_id=event_id,
                    event_timestamp=ts,
                    response_id=resp_id,
                    is_opening=True,
                    actions_by_id=fs.actions_by_id,
                    steps_by_response_id=fs.steps_by_response_id,
                )
                fs.steps.append(new_step)
                if in_suffix:
                    fs.touched_step_indices.add(new_idx)
            return

    # From here on, payload is either `{ step }` (agent / non-user-system) or new `{ action }`.
    # R5: response_id matches an existing step_k (and not R2).
    if resp_id is not None and resp_id in fs.steps_by_response_id:
        step_k_idx = fs.steps_by_response_id[resp_id]
        step_k = _ensure_mutable_step(fs, step_k_idx)
        if norm.payload_kind == "step":
            assert ev.step is not None
            _merge_step_event_into_draft(
                step_k,
                step_k_idx,
                ev.step,
                event_id=event_id,
                event_timestamp=ts,
                response_id=resp_id,
                is_opening=False,
                actions_by_id=fs.actions_by_id,
                steps_by_response_id=fs.steps_by_response_id,
            )
        else:
            assert ev.action is not None
            _merge_standalone_action_into_draft(
                step_k,
                step_k_idx,
                ev.action,
                event_id=event_id,
                event_timestamp=ts,
                response_id=resp_id,
                is_opening=False,
                actions_by_id=fs.actions_by_id,
                steps_by_response_id=fs.steps_by_response_id,
            )
        if in_suffix:
            fs.touched_step_indices.add(step_k_idx)
        return

    # R9: { step } (agent) with ONLY metrics and/or stop_reason.
    if norm.payload_kind == "step":
        assert ev.step is not None
        if _is_r9_late_metrics_or_stop(ev.step):
            target_agent_idx: int | None = None
            if fs.current_step_idx is not None and fs.steps[fs.current_step_idx].source == "agent":
                target_agent_idx = fs.current_step_idx
            else:
                for cand_idx in range(len(fs.steps) - 1, -1, -1):
                    if fs.steps[cand_idx].source == "agent":
                        target_agent_idx = cand_idx
                        break
            if target_agent_idx is not None:
                target_agent = _ensure_mutable_step(fs, target_agent_idx)
                _merge_step_event_into_draft(
                    target_agent,
                    target_agent_idx,
                    ev.step,
                    event_id=event_id,
                    event_timestamp=ts,
                    response_id=resp_id,
                    is_opening=False,
                    actions_by_id=fs.actions_by_id,
                    steps_by_response_id=fs.steps_by_response_id,
                )
                if in_suffix:
                    fs.touched_step_indices.add(target_agent_idx)
            return
        if ev.step.source == "agent" and _is_empty_agent_step_event(ev.step):
            return

    # R6 (IDLE), R7 (GENERATING coalesce), R8 (GENERATING open new), R10 (OBSERVED open new).
    open_new = False
    if fs.turn_state == "IDLE":
        # R6
        open_new = True
    elif fs.turn_state == "GENERATING":
        assert fs.current_step_idx is not None
        cur_step = fs.steps[fs.current_step_idx]
        coalesce_r7 = (resp_id is not None and resp_id == cur_step.response_id) or (
            resp_id is None and cur_step.stop_reason is None
        )
        open_new = not coalesce_r7
    else:
        # R10 (OBSERVED)
        open_new = True

    if open_new:
        step_source = ev.step.source if norm.payload_kind == "step" and ev.step else "agent"
        target_idx = len(fs.steps)
        target_step = _StepDraft(opening_event_id=event_id, source=step_source)
        fs.steps.append(target_step)
        fs.current_step_idx = target_idx
        is_opening = True
    else:
        assert fs.current_step_idx is not None
        target_idx = fs.current_step_idx
        target_step = _ensure_mutable_step(fs, target_idx)
        is_opening = False

    if norm.payload_kind == "step":
        assert ev.step is not None
        _merge_step_event_into_draft(
            target_step,
            target_idx,
            ev.step,
            event_id=event_id,
            event_timestamp=ts,
            response_id=resp_id,
            is_opening=is_opening,
            actions_by_id=fs.actions_by_id,
            steps_by_response_id=fs.steps_by_response_id,
        )
    else:
        assert ev.action is not None
        _merge_standalone_action_into_draft(
            target_step,
            target_idx,
            ev.action,
            event_id=event_id,
            event_timestamp=ts,
            response_id=resp_id,
            is_opening=is_opening,
            actions_by_id=fs.actions_by_id,
            steps_by_response_id=fs.steps_by_response_id,
        )

    if in_suffix:
        fs.touched_step_indices.add(target_idx)
    fs.turn_state = "GENERATING"


def _fold_events_into_state(
    fs: _FoldState,
    events: Sequence[_NormalizedEvent],
    *,
    in_suffix: bool,
    fork_event_ids: set[str],
    checkpoints: dict[str, _FoldCheckpoint],
    last_opened_step: dict[str, int] | None = None,
) -> None:
    """Fold ``events`` into ``fs``, capturing immutable checkpoints at every fork event."""
    for norm in events:
        _fold_single_event(fs, norm, in_suffix=in_suffix)
        eid = norm.record.event.event_id
        if last_opened_step is not None and fs.steps:
            last_opened_step[eid] = len(fs.steps)
        if eid in fork_event_ids:
            checkpoints[eid] = _snapshot_fold_state(fs)


# ---------------------------------------------------------------------------
# Draft -> Consolidated Model Builders (Faithful Invalid-Output Policy)
# ---------------------------------------------------------------------------


def _build_action(draft: _ActionDraft) -> tuple[Action, bool]:
    """Convert ``_ActionDraft`` to a consolidated ``Action`` and report whether ``name`` is set."""
    src = draft.data
    kwargs: dict[str, Any] = {
        "action_id": draft.action_id,
        # Supply all default_factory=list fields explicitly so Pydantic's model_construct()
        # skips inspect.signature(list) on every constructed Action.
        "event_ids": list(draft.event_ids) if draft.event_ids else [],
        "output": [],
    }
    fields_set: set[str] = {"action_id"}

    if draft.event_ids:
        fields_set.add("event_ids")

    for name in (
        "type",
        "parent_action_id",
        "executor",
        "environment_name",
        "task_id",
        "task_detached",
        "errored",
        "error",
        "uri",
        "arguments",
        "approval",
        "canonical",
        "model",
        "metrics",
        "start_time",
        "end_time",
        "truncated_fields",
        "extensions",
    ):
        val = getattr(src, name)
        if val is not None:
            kwargs[name] = _deep_copy_value(val)
            fields_set.add(name)

    if draft.output:
        output_parts = [_deep_copy_model(part) for part in draft.output]
        _hydrate_content_parts(output_parts)
        kwargs["output"] = output_parts
        fields_set.add("output")

    canonical = kwargs.get("canonical")
    if isinstance(canonical, CanonicalAction):
        _hydrate_canonical_action(canonical)

    has_valid_name = isinstance(src.name, str) and len(src.name) > 0
    if src.name is not None:
        kwargs["name"] = src.name
        fields_set.add("name")
    else:
        kwargs["name"] = cast(Any, None)

    action = Action.model_construct(_fields_set=fields_set, **kwargs)
    _set_extra(action, src.model_extra)
    return action, has_valid_name


def _build_step(
    draft: _StepDraft,
    *,
    step_id: int,
    original_trajectory_id: str | None = None,
    original_trajectory_reason: str | None = None,
) -> tuple[Step, list[str]]:
    """Convert ``_StepDraft`` to a consolidated ``Step``, returning action IDs missing ``name``."""
    kwargs: dict[str, Any] = {
        "step_id": step_id,
        "source": draft.source,
        # Supply all default_factory=list fields explicitly to avoid inspect.signature(list).
        "event_ids": list(draft.event_ids) if draft.event_ids else [],
        "content": [],
        "actions": [],
        "citations": [],
    }
    fields_set: set[str] = {"step_id", "source"}

    if draft.event_ids:
        fields_set.add("event_ids")

    eff_orig_tid = (
        draft.original_trajectory_id
        if draft.original_trajectory_id is not None
        else original_trajectory_id
    )
    eff_orig_reason = (
        draft.original_trajectory_reason
        if draft.original_trajectory_reason is not None
        else original_trajectory_reason
    )
    if eff_orig_tid is not None:
        kwargs["original_trajectory_id"] = eff_orig_tid
        fields_set.add("original_trajectory_id")
    if eff_orig_reason is not None:
        kwargs["original_trajectory_reason"] = eff_orig_reason
        fields_set.add("original_trajectory_reason")

    for name in (
        "agent_name",
        "start_time",
        "end_time",
        "model",
        "compaction",
        "error",
        "stop_reason",
        "truncated_fields",
        "extensions",
    ):
        val = getattr(draft, name)
        if val is not None:
            kwargs[name] = _deep_copy_value(val)
            fields_set.add(name)

    if draft.content:
        content_parts = [_deep_copy_model(part) for part in draft.content]
        _hydrate_content_parts(content_parts)
        kwargs["content"] = content_parts
        fields_set.add("content")

    missing_action_names: list[str] = []
    if draft.actions:
        built_actions: list[Action] = []
        for act_draft in draft.actions:
            built, has_name = _build_action(act_draft)
            built_actions.append(built)
            if not has_name:
                missing_action_names.append(act_draft.action_id)
        kwargs["actions"] = built_actions
        fields_set.add("actions")

    if draft.citations:
        kwargs["citations"] = [_deep_copy_model(c) for c in draft.citations]
        fields_set.add("citations")

    # Appendix A Row 4: copy event.response_id into Step.metrics.response_id ONLY when
    # Step.metrics is already present (never fabricate an empty StepMetrics).
    if draft.metrics is not None:
        metrics_copy = _deep_copy_model(draft.metrics)
        if metrics_copy.response_id is None and draft.response_id is not None:
            metrics_copy.response_id = draft.response_id
            metrics_copy.model_fields_set.add("response_id")
        kwargs["metrics"] = metrics_copy
        fields_set.add("metrics")

    step = Step.model_construct(_fields_set=fields_set, **kwargs)
    _set_extra(step, draft.extra)
    return step, missing_action_names


def _build_agent(patch: AgentMetadataPatch | None) -> tuple[AgentMetadata | None, bool, str]:
    """Convert ``AgentMetadataPatch`` to ``AgentMetadata``.

    Returns ``(agent_or_none, has_valid_name, missing_field_path)``.
    """
    if patch is None:
        return None, False, "trajectory.agent"

    kwargs: dict[str, Any] = {
        "skills": [],
        "mcp_servers": [],
        "subagents": [],
        "tools": [],
    }
    fields_set: set[str] = set()
    for name in (
        "version",
        "role",
        "identifier",
        "model",
        "system_instructions",
        "truncated_fields",
        "extensions",
    ):
        val = getattr(patch, name)
        if val is not None:
            kwargs[name] = _deep_copy_value(val)
            fields_set.add(name)

    for list_name in ("skills", "mcp_servers", "subagents", "tools"):
        items = getattr(patch, list_name)
        if items:
            kwargs[list_name] = [_deep_copy_model(item) for item in items]
            fields_set.add(list_name)

    has_valid_name = isinstance(patch.name, str) and len(patch.name) > 0
    if patch.name is not None:
        kwargs["name"] = patch.name
        fields_set.add("name")
    else:
        kwargs["name"] = cast(Any, None)

    agent = AgentMetadata.model_construct(_fields_set=fields_set, **kwargs)
    _set_extra(agent, patch.model_extra)
    return agent, has_valid_name, "trajectory.agent.name"


def _build_trajectory(
    patch: TrajectoryPatch,
    *,
    is_displaced_child: bool,
    parent_trajectory_id: str | None = None,
    parent_reason: str | None = None,
    parent_event_id: str | None = None,
    parent_step_id: int | None = None,
    parent_steps_excluded: bool | None = None,
    fallback_start_time: str | None = None,
    fallback_end_time: str | None = None,
) -> tuple[Trajectory, bool, str]:
    """Convert ``TrajectoryPatch`` into a consolidated ``Trajectory`` without fabricating names."""
    kwargs: dict[str, Any] = {
        "child_trajectory_ids": [],
        "environments": [],
        "tags": [],
    }
    fields_set: set[str] = set()

    if is_displaced_child:
        if parent_trajectory_id is not None:
            kwargs["parent_trajectory_id"] = parent_trajectory_id
            fields_set.add("parent_trajectory_id")
        if parent_reason is not None:
            kwargs["parent_reason"] = parent_reason
            fields_set.add("parent_reason")
        if parent_event_id is not None:
            kwargs["parent_event_id"] = parent_event_id
            fields_set.add("parent_event_id")
        if parent_step_id is not None:
            kwargs["parent_step_id"] = parent_step_id
            fields_set.add("parent_step_id")
        if parent_steps_excluded is not None:
            kwargs["parent_steps_excluded"] = parent_steps_excluded
            fields_set.add("parent_steps_excluded")
    else:
        for name in (
            "parent_trajectory_id",
            "parent_reason",
            "parent_event_id",
            "parent_action_id",
            "parent_steps_excluded",
        ):
            val = getattr(patch, name)
            if val is not None:
                kwargs[name] = val
                fields_set.add(name)

    for name in (
        "version",
        "title",
        "principal",
        "status",
        "error",
        "final_metrics",
        "notes",
        "truncated_fields",
        "extensions",
    ):
        val = getattr(patch, name)
        if val is not None:
            kwargs[name] = _deep_copy_value(val)
            fields_set.add(name)

    if patch.environments:
        kwargs["environments"] = [_deep_copy_model(env) for env in patch.environments]
        fields_set.add("environments")
    if patch.tags:
        kwargs["tags"] = list(patch.tags)
        fields_set.add("tags")

    if fallback_start_time is not None:
        kwargs["start_time"] = fallback_start_time
        fields_set.add("start_time")
    if fallback_end_time is not None:
        kwargs["end_time"] = fallback_end_time
        fields_set.add("end_time")

    agent, has_valid_agent_name, missing_path = _build_agent(patch.agent)
    if agent is not None:
        kwargs["agent"] = agent
        fields_set.add("agent")
    else:
        kwargs["agent"] = cast(Any, None)

    trajectory = Trajectory.model_construct(_fields_set=fields_set, **kwargs)
    _set_extra(trajectory, patch.model_extra)
    return trajectory, has_valid_agent_name, missing_path


def _resolve_header_compaction_refs(
    steps: Sequence[Step],
    *,
    header_event_ids: set[str],
    aliases: dict[str, str | None],
) -> None:
    """Resolve ``CompactionInfo`` references pointing to pre-Step-1 header events to Step ``1``."""
    if not steps or not header_event_ids:
        return
    for step in steps:
        comp = step.compaction
        if comp is None:
            continue
        if comp.event_id_start is not None and comp.step_id_start is None:
            resolved_start = aliases.get(comp.event_id_start, comp.event_id_start)
            if resolved_start in header_event_ids:
                comp.step_id_start = 1
                comp.model_fields_set.add("step_id_start")
        if comp.event_id_end is not None and comp.step_id_end is None:
            resolved_end = aliases.get(comp.event_id_end, comp.event_id_end)
            if resolved_end in header_event_ids:
                comp.step_id_end = 1
                comp.model_fields_set.add("step_id_end")


def _order_trajectories_topologically(
    entries: Sequence[tuple[int, TrajectoryWithSteps]],
) -> list[TrajectoryWithSteps]:
    """Order roots first (first-appearance), then children topologically in rank order."""
    by_id = {tws.trajectory_id: tws for _, tws in entries}
    ordered: list[TrajectoryWithSteps] = []
    emitted: set[str] = set()

    roots = [
        (rank, tws)
        for rank, tws in entries
        if (
            tws.trajectory.parent_trajectory_id is None
            or tws.trajectory.parent_trajectory_id not in by_id
        )
    ]
    roots.sort(key=lambda pair: pair[0])
    for _, tws in roots:
        ordered.append(tws)
        emitted.add(tws.trajectory_id)

    remaining = [(rank, tws) for rank, tws in entries if tws.trajectory_id not in emitted]
    remaining.sort(key=lambda pair: pair[0])

    while remaining:
        progressed = False
        next_remaining: list[tuple[int, TrajectoryWithSteps]] = []
        for rank, tws in remaining:
            parent_id = tws.trajectory.parent_trajectory_id
            if parent_id is None or parent_id in emitted:
                ordered.append(tws)
                emitted.add(tws.trajectory_id)
                progressed = True
            else:
                next_remaining.append((rank, tws))
        if not progressed:
            for _, tws in next_remaining:
                ordered.append(tws)
                emitted.add(tws.trajectory_id)
            break
        remaining = next_remaining

    return ordered


def _reconstruct_path(
    dag: _TrajectoryDag,
    leaf_id: str | None,
) -> list[_NormalizedEvent]:
    """Walk ``dag.prev`` backward from ``leaf_id`` to ``None`` and return root-to-leaf events."""
    chain: list[_NormalizedEvent] = []
    curr = leaf_id
    while curr is not None:
        chain.append(dag.nodes[curr])
        curr = dag.prev[curr]
    chain.reverse()
    return chain


def _resolve_non_step_anchor(dag: _TrajectoryDag, event_id: str) -> tuple[bool, str | None]:
    """Dereference standalone ``branch`` aliases and off-``prev`` patch anchors (cycle-safe)."""
    curr: str | None = event_id
    resolved = False
    seen: set[str] = set()
    while curr is not None and curr not in seen:
        seen.add(curr)
        if curr in dag.aliases:
            curr = dag.aliases[curr]
            resolved = True
        elif curr in dag.non_step_anchors:
            curr = dag.non_step_anchors[curr]
            resolved = True
        else:
            break
    return resolved, curr


def _is_ancestor(
    dag: _TrajectoryDag,
    candidate_id: str,
    tip_id: str | None,
) -> bool:
    """Return ``True`` when ``candidate_id`` lies on ``tip_id``'s predecessor chain."""
    curr = tip_id
    while curr is not None:
        if curr == candidate_id:
            return True
        curr = dag.prev[curr]
    return False


def _index_declared_actions(
    dag: _TrajectoryDag,
    event_id: str,
    norm: _NormalizedEvent,
) -> None:
    """Record declaring ``event_id`` for each ``action_id`` in ``norm`` on the active branch."""
    ev = norm.record.event
    parent_id = dag.prev.get(event_id)
    if norm.payload_kind == "step" and ev.step is not None:
        for act in ev.step.actions:
            if act.action_id:
                existing = dag.action_decl_event.get(act.action_id)
                if existing is None or not _is_ancestor(dag, existing, parent_id):
                    dag.action_decl_event[act.action_id] = event_id
    elif norm.payload_kind == "action" and ev.action is not None and ev.action.action_id:
        existing = dag.action_decl_event.get(ev.action.action_id)
        if existing is None or not _is_ancestor(dag, existing, parent_id):
            dag.action_decl_event[ev.action.action_id] = event_id


def _find_displaced_tip_for_event(
    dag: _TrajectoryDag,
    decl_id: str,
) -> int | None:
    """Return the index into ``dag.displaced_tips`` owning ``decl_id``, or ``None``.

    Walks active trunk ancestors first, then displaced tips in chronological order
    (matching Phase 2 ownership assignment) so nested branch-off-a-branch chains route
    late action updates to the exact branch owning ``decl_id``.
    """
    visited: set[str] = set()
    curr = dag.head
    while curr is not None:
        visited.add(curr)
        curr = dag.prev[curr]

    for idx, (leaf_id, _reason) in enumerate(dag.displaced_tips):
        curr = leaf_id
        while curr is not None and curr not in visited:
            if curr == decl_id:
                return idx
            visited.add(curr)
            curr = dag.prev[curr]
    return None


# ---------------------------------------------------------------------------
# Public API: StreamConsolidator & consolidate()
# ---------------------------------------------------------------------------


class StreamConsolidator:
    """Stateful collector with pure, repeatable Three-Phase ATIF v2.x stream consolidation.

    Records passed to :meth:`feed` / :meth:`feed_all` are deep-copied on ingest so subsequent
    caller mutations cannot corrupt internal state. Calling :meth:`finalize` never mutates
    accumulated events and replaces :attr:`findings` cleanly so repeated or incremental calls
    produce identical, non-duplicated diagnostics.

    Note:
        ``Finding.line`` values emitted during consolidation represent the **1-based fed-record
        sequence index** (counting every record passed to :meth:`feed` / :meth:`feed_all`),
        which may differ from physical NDJSON file line numbers on headerless streams or streams
        where repeated ``meta`` lines or unknown records were dropped prior to consolidation.
    """

    def __init__(self) -> None:
        self._meta: DocumentMeta | None = None
        self._meta_extra: dict[str, Any] = {}
        self._conflicting_metas: list[tuple[int, str]] = []
        self._events: list[tuple[int, EventRecord]] = []
        self._extensions: list[ExtensionRecord] = []
        self._unknown_records: list[UnknownRecord] = []
        self._record_count: int = 0
        self._findings: list[Finding] = []

    @property
    def findings(self) -> list[Finding]:
        """Deterministic diagnostics from the latest :meth:`finalize` call.

        ``Finding.line`` (when set) is the 1-based fed-record sequence index.
        """
        return list(self._findings)

    def feed(self, record: AtifRecord) -> None:
        """Ingest a single :data:`~atif.v2.records.AtifRecord` into the consolidator log."""
        if isinstance(record, MetaRecord):
            self._record_count += 1
            if record.meta.document_type != "events":
                raise ValueError(
                    "StreamConsolidator only accepts 'events' meta records, "
                    f"got document_type={record.meta.document_type!r}"
                )
            if self._meta is None:
                self._meta = _deep_copy_model(record.meta)
                self._meta_extra = (
                    _deep_copy_value(dict(record.model_extra)) if record.model_extra else {}
                )
            elif record.meta.schema_version != self._meta.schema_version:
                self._conflicting_metas.append((self._record_count, record.meta.schema_version))
            return
        if isinstance(record, EventRecord):
            self._record_count += 1
            self._events.append((self._record_count, _deep_copy_model(record)))
            return
        if isinstance(record, ExtensionRecord):
            self._record_count += 1
            self._extensions.append(_deep_copy_model(record))
            return
        if isinstance(record, UnknownRecord):
            self._record_count += 1
            self._unknown_records.append(_deep_copy_model(record))
            return
        raise ValueError(
            f"Record type {getattr(record, 'type', type(record).__name__)!r} is not allowed "
            "in ATIF v2 'events' consolidation."
        )

    def feed_all(self, records: Iterable[AtifRecord]) -> None:
        """Ingest every record yielded by ``records`` in encounter order."""
        for record in records:
            self.feed(record)

    def finalize(
        self,
        *,
        create_time: str | None = None,
        self_contained: bool = False,
        truncation: None = None,
    ) -> AtifTrajectoriesDocument:
        """Run Phases 1–3 purely over all fed records and return a hydrated document.

        Args:
            create_time: Optional RFC 3339 timestamp for the consolidated output document's
                ``meta.create_time`` (left unset when omitted so consolidation remains
                deterministic and never copies the input event file's ``meta.create_time``).
            self_contained: When ``False`` (default), emit displaced branches in Delta Mode
                (omitting unchanged shared prefix steps and setting ``parent_steps_excluded=True``
                when prefix steps are omitted). When ``True``, retain copied prefix steps stamped
                with ``original_trajectory_id`` and ``original_trajectory_reason``.
            truncation: Reserved for Wave 2 inline truncation & blob offloading; passing any
                non-``None`` value raises :class:`NotImplementedError`.
        """
        if truncation is not None:
            raise NotImplementedError("Phase 3 truncation is reserved for Wave 2")

        findings: list[Finding] = []
        schema_version = self._meta.schema_version if self._meta is not None else "ATIF-v2.0"
        for meta_line, conflict_version in self._conflicting_metas:
            findings.append(
                Finding(
                    rule_id="consolidation-invalid-event-payload",
                    severity=Severity.ERROR,
                    message=(
                        f"Repeated meta record declares conflicting schema_version "
                        f"{conflict_version!r} (expected {schema_version!r}); keeping initial meta."
                    ),
                    line=meta_line,
                    field_path="meta.schema_version",
                )
            )
        is_newer_minor = bool(_NEWER_V2_MINOR_RE.match(schema_version))
        effective_create_time = create_time

        out_meta = DocumentMeta(
            schema_version=schema_version,
            document_type="trajectories",
            create_time=effective_create_time,
            extensions=(
                _deep_copy_value(self._meta.extensions)
                if self._meta is not None and self._meta.extensions is not None
                else None
            ),
        )
        if self._meta is not None and self._meta.model_extra:
            _set_extra(out_meta, self._meta.model_extra)

        # ------------------------------------------------------------------
        # Phase 1: Envelope/payload check, dedup, session folding, DAG links
        # ------------------------------------------------------------------
        sessions_order: list[str] = []
        sessions_by_id: dict[str, Session] = {}
        seen_session_events: set[tuple[str, str]] = set()

        def _ensure_session(session_id: str) -> Session:
            sess = sessions_by_id.get(session_id)
            if sess is None:
                sess = Session()
                sessions_by_id[session_id] = sess
                sessions_order.append(session_id)
            return sess

        dags_order: list[str] = []
        dags_by_id: dict[str, _TrajectoryDag] = {}
        rank_counter = 0

        for line_no, rec in self._events:
            ev = rec.event
            present_payloads = [k for k in _PAYLOAD_KEYS if getattr(ev, k) is not None]
            has_branch = ev.branch is not None

            if not ev.event_id:
                findings.append(
                    Finding(
                        rule_id="consolidation-invalid-event-payload",
                        severity=Severity.ERROR,
                        message="Event record has an empty event_id.",
                        line=line_no,
                        trajectory_id=rec.trajectory_id,
                        field_path="event.event_id",
                    )
                )
                continue

            if len(present_payloads) > 1:
                findings.append(
                    Finding(
                        rule_id="consolidation-invalid-event-payload",
                        severity=Severity.ERROR,
                        message=(
                            "Event record specifies multiple mutually exclusive payloads: "
                            f"{', '.join(present_payloads)}."
                        ),
                        line=line_no,
                        trajectory_id=rec.trajectory_id,
                        field_path="event",
                    )
                )
                continue

            payload_kind: _PayloadKind
            if len(present_payloads) == 0:
                if has_branch:
                    payload_kind = "branch_only"
                elif is_newer_minor and ev.model_extra:
                    payload_kind = "unknown_minor"
                else:
                    findings.append(
                        Finding(
                            rule_id="consolidation-invalid-event-payload",
                            severity=Severity.ERROR,
                            message=(
                                "Event record carries no recognized payload or branch directive."
                            ),
                            line=line_no,
                            trajectory_id=rec.trajectory_id,
                            field_path="event",
                        )
                    )
                    continue
            else:
                payload_kind = present_payloads[0]

            # Session events: require non-empty session_id and forbid trajectory_id.
            if payload_kind == "session":
                if not rec.session_id:
                    findings.append(
                        Finding(
                            rule_id="consolidation-invalid-event-payload",
                            severity=Severity.ERROR,
                            message="Session event is missing required non-empty session_id.",
                            line=line_no,
                            field_path="session_id",
                        )
                    )
                    continue
                if rec.trajectory_id is not None:
                    findings.append(
                        Finding(
                            rule_id="consolidation-invalid-event-payload",
                            severity=Severity.ERROR,
                            message="Session event must omit trajectory_id.",
                            line=line_no,
                            trajectory_id=rec.trajectory_id,
                            field_path="trajectory_id",
                        )
                    )
                    continue

                sess_key = (rec.session_id, ev.event_id)
                if sess_key in seen_session_events:
                    findings.append(
                        Finding(
                            rule_id="consolidation-duplicate-event-id",
                            severity=Severity.WARNING,
                            message=(
                                f"Duplicate session event_id {ev.event_id!r} in session "
                                f"{rec.session_id!r}; keeping first occurrence."
                            ),
                            line=line_no,
                            field_path="event.event_id",
                        )
                    )
                    continue
                seen_session_events.add(sess_key)

                if has_branch:
                    findings.append(
                        Finding(
                            rule_id="consolidation-branch-ignored",
                            severity=Severity.WARNING,
                            message=(
                                "event.branch is not allowed with a 'session' payload; "
                                "ignoring branch directive and keeping payload."
                            ),
                            line=line_no,
                            field_path="event.branch",
                        )
                    )

                assert ev.session is not None
                session_obj = _ensure_session(rec.session_id)
                _merge_session_patch(session_obj, ev.session)
                continue

            # Forward-compatible unknown ATIF-v2.<n> payload without trajectory_id: skip quietly.
            if payload_kind == "unknown_minor" and rec.trajectory_id is None:
                if rec.session_id:
                    _ensure_session(rec.session_id)
                continue

            if not rec.trajectory_id:
                findings.append(
                    Finding(
                        rule_id="consolidation-invalid-event-payload",
                        severity=Severity.ERROR,
                        message=(
                            f"Non-session {payload_kind!r} event is missing required non-empty "
                            "trajectory_id."
                        ),
                        line=line_no,
                        field_path="trajectory_id",
                    )
                )
                continue

            if rec.session_id == "":
                findings.append(
                    Finding(
                        rule_id="consolidation-invalid-event-payload",
                        severity=Severity.ERROR,
                        message="Event record carries an empty session_id.",
                        line=line_no,
                        trajectory_id=rec.trajectory_id,
                        field_path="session_id",
                    )
                )
                continue

            if payload_kind == "action" and ev.action is not None and not ev.action.action_id:
                findings.append(
                    Finding(
                        rule_id="consolidation-invalid-event-payload",
                        severity=Severity.ERROR,
                        message="Action event carries an empty action_id.",
                        line=line_no,
                        trajectory_id=rec.trajectory_id,
                        field_path="event.action.action_id",
                    )
                )
                continue

            tid = rec.trajectory_id
            dag = dags_by_id.get(tid)
            if dag is None:
                dag = _TrajectoryDag(trajectory_id=tid, first_seen_rank=rank_counter)
                rank_counter += 1
                dags_by_id[tid] = dag
                dags_order.append(tid)

            if ev.event_id in dag.seen_event_ids:
                findings.append(
                    Finding(
                        rule_id="consolidation-duplicate-event-id",
                        severity=Severity.WARNING,
                        message=(
                            f"Duplicate event_id {ev.event_id!r} in trajectory {tid!r}; "
                            "keeping first occurrence."
                        ),
                        line=line_no,
                        trajectory_id=tid,
                        field_path="event.event_id",
                    )
                )
                continue
            dag.seen_event_ids.add(ev.event_id)

            if rec.session_id is not None:
                _ensure_session(rec.session_id)
                if dag.session_id is None:
                    dag.session_id = rec.session_id

            has_effective_branch = False
            if has_branch:
                if payload_kind in ("trajectory", "action"):
                    findings.append(
                        Finding(
                            rule_id="consolidation-branch-ignored",
                            severity=Severity.WARNING,
                            message=(
                                f"event.branch is not allowed with a {payload_kind!r} payload; "
                                "ignoring branch directive and keeping payload."
                            ),
                            line=line_no,
                            trajectory_id=tid,
                            field_path="event.branch",
                        )
                    )
                else:
                    has_effective_branch = True

            # Trajectory metadata patches accumulate off `prev` per trajectory_id so root
            # branches and all displaced children inherit shared metadata automatically.
            if payload_kind == "trajectory":
                assert ev.trajectory is not None
                _merge_trajectory_patch(dag.trajectory_patch, ev.trajectory)
                dag.trajectory_event_timestamps.append(ev.timestamp)
                dag.non_step_anchors[ev.event_id] = dag.head
                if not dag.has_execution_event:
                    dag.pre_step_header_event_ids.add(ev.event_id)
                continue

            norm = _NormalizedEvent(
                line=line_no,
                record=rec,
                payload_kind=payload_kind,
                has_effective_branch=has_effective_branch,
            )

            if has_effective_branch:
                assert ev.branch is not None
                after_id = ev.branch.after_event_id
                target_known = True
                target_node: str | None = None
                if after_id is not None:
                    if after_id in dag.nodes:
                        target_node = after_id
                    elif after_id in dag.aliases:
                        target_node = dag.aliases[after_id]
                    else:
                        target_known = False

                if not target_known:
                    findings.append(
                        Finding(
                            rule_id="consolidation-unknown-branch-target",
                            severity=Severity.WARNING,
                            message=(
                                f"event.branch.after_event_id {after_id!r} does not reference an "
                                f"earlier event in trajectory {tid!r}; appending linearly."
                            ),
                            line=line_no,
                            trajectory_id=tid,
                            field_path="event.branch.after_event_id",
                        )
                    )
                    if payload_kind == "branch_only":
                        dag.aliases[ev.event_id] = dag.head
                    else:
                        dag.prev[ev.event_id] = dag.head
                        dag.nodes[ev.event_id] = norm
                        dag.head = ev.event_id
                        if payload_kind in ("step", "action"):
                            dag.has_execution_event = True
                            _index_declared_actions(dag, ev.event_id, norm)
                else:
                    if dag.head is not None and target_node != dag.head:
                        dag.displaced_tips.append((dag.head, ev.branch.reason))
                    dag.head = target_node
                    if payload_kind == "branch_only":
                        dag.aliases[ev.event_id] = dag.head
                    else:
                        dag.prev[ev.event_id] = dag.head
                        dag.nodes[ev.event_id] = norm
                        dag.head = ev.event_id
                        if payload_kind in ("step", "action"):
                            dag.has_execution_event = True
                            _index_declared_actions(dag, ev.event_id, norm)
            elif payload_kind == "action":
                assert ev.action is not None
                dag.has_execution_event = True
                decl_id = dag.action_decl_event.get(ev.action.action_id)
                if decl_id is not None and not _is_ancestor(dag, decl_id, dag.head):
                    tip_idx = _find_displaced_tip_for_event(dag, decl_id)
                    if tip_idx is not None:
                        old_leaf, old_reason = dag.displaced_tips[tip_idx]
                        dag.prev[ev.event_id] = old_leaf
                        dag.nodes[ev.event_id] = norm
                        dag.displaced_tips[tip_idx] = (ev.event_id, old_reason)
                    else:
                        dag.prev[ev.event_id] = dag.head
                        dag.nodes[ev.event_id] = norm
                        dag.head = ev.event_id
                else:
                    dag.prev[ev.event_id] = dag.head
                    dag.nodes[ev.event_id] = norm
                    dag.head = ev.event_id
                    _index_declared_actions(dag, ev.event_id, norm)
            else:
                dag.prev[ev.event_id] = dag.head
                dag.nodes[ev.event_id] = norm
                dag.head = ev.event_id
                if payload_kind == "step":
                    dag.has_execution_event = True
                    _index_declared_actions(dag, ev.event_id, norm)

        # ------------------------------------------------------------------
        # Phase 1 (cont.) & Phase 2: Path Extraction, DAG-Shared Fold & Trimming
        # ------------------------------------------------------------------
        ranked_trajectories: list[tuple[int, TrajectoryWithSteps]] = []
        explicit_traj_ids: set[str] = set(dags_order)
        used_trajectory_ids: set[str] = set(dags_order)
        branch_counters: dict[tuple[str, str], int] = {}
        displaced_descendants: dict[str, list[str]] = {}
        folded_events_by_traj: dict[str, set[str]] = {}
        event_owner_by_dag: dict[str, dict[str, str]] = {}
        last_opened_step_by_dag: dict[str, dict[str, int]] = {}

        for tid in dags_order:
            dag = dags_by_id[tid]
            owner_of_event: dict[str, str] = {}
            event_owner_by_dag[tid] = owner_of_event
            dag_last_opened_step: dict[str, int] = {}
            last_opened_step_by_dag[tid] = dag_last_opened_step
            full_steps_by_traj: dict[str, list[Step]] = {}
            step_drafts_by_traj: dict[str, list[_StepDraft]] = {}
            checkpoints: dict[str, _FoldCheckpoint] = {}
            child_base_patch = _base_metadata_patch(dag.trajectory_patch)

            # 2a. Pre-pass topology discovery: identify all fork nodes & parent-child branch
            # relationships in O(events) so each event in the DAG is folded at most once.
            trunk_path = _reconstruct_path(dag, dag.head)
            branch_owner_of_event: dict[str, int] = {
                norm.record.event.event_id: -1 for norm in trunk_path
            }
            trunk_folded_events = folded_events_by_traj.setdefault(tid, set())
            for norm in trunk_path:
                ev_id = norm.record.event.event_id
                owner_of_event[ev_id] = tid
                trunk_folded_events.add(ev_id)

            displaced_specs: list[tuple[str | None, list[_NormalizedEvent], str | None, int]] = []
            fork_event_ids: set[str] = set()
            parent_branches_with_children: set[int] = set()

            for leaf_id, branch_reason in dag.displaced_tips:
                if leaf_id in branch_owner_of_event:
                    continue
                suffix_rev: list[_NormalizedEvent] = []
                curr: str | None = leaf_id
                while curr is not None and curr not in branch_owner_of_event:
                    suffix_rev.append(dag.nodes[curr])
                    curr = dag.prev[curr]
                fork_event_id: str | None = curr
                suffix = list(reversed(suffix_rev))

                # Skip chains containing no step or action events (SPEC Phase 1.3).
                if not any(item.payload_kind in ("step", "action") for item in suffix):
                    continue

                parent_branch_idx = (
                    branch_owner_of_event[fork_event_id] if fork_event_id is not None else -1
                )
                my_branch_idx = len(displaced_specs)
                for item in suffix:
                    branch_owner_of_event[item.record.event.event_id] = my_branch_idx
                if fork_event_id is not None:
                    fork_event_ids.add(fork_event_id)
                    parent_branches_with_children.add(parent_branch_idx)
                displaced_specs.append((fork_event_id, suffix, branch_reason, parent_branch_idx))

            # 2b. Trunk fold (capturing immutable CoW checkpoints at every fork node).
            trunk_state = _FoldState()
            _fold_events_into_state(
                trunk_state,
                trunk_path,
                in_suffix=True,
                fork_event_ids=fork_event_ids,
                checkpoints=checkpoints,
                last_opened_step=dag_last_opened_step,
            )
            trunk_steps: list[Step] = []
            trunk_missing_actions: list[tuple[int, str]] = []
            for idx, step_draft in enumerate(trunk_state.steps, start=1):
                built_step, missing_acts = _build_step(step_draft, step_id=idx)
                trunk_steps.append(built_step)
                for act_id in missing_acts:
                    trunk_missing_actions.append((idx, act_id))

            _resolve_header_compaction_refs(
                trunk_steps,
                header_event_ids=trunk_state.header_event_ids | dag.pre_step_header_event_ids,
                aliases=dag.aliases,
            )
            full_steps_by_traj[tid] = trunk_steps
            step_drafts_by_traj[tid] = trunk_state.steps
            branch_idx_to_tid: dict[int, str] = {-1: tid}

            fallback_start: str | None = None
            fallback_end: str | None = None
            trunk_timestamps = [*dag.trajectory_event_timestamps, *trunk_state.event_timestamps]
            if not trunk_steps and trunk_timestamps:
                for ts in trunk_timestamps:
                    fallback_start = _min_ts(fallback_start, ts)
                    fallback_end = _max_ts(fallback_end, ts)

            trunk_traj, has_agent_name, agent_missing_path = _build_trajectory(
                dag.trajectory_patch,
                is_displaced_child=False,
                fallback_start_time=fallback_start,
                fallback_end_time=fallback_end,
            )
            if not has_agent_name:
                findings.append(
                    Finding(
                        rule_id="consolidation-missing-agent-name",
                        severity=Severity.ERROR,
                        message=(
                            f"Consolidated trajectory {tid!r} never received a required agent.name."
                        ),
                        trajectory_id=tid,
                        field_path=agent_missing_path,
                    )
                )
            for step_id, act_id in trunk_missing_actions:
                findings.append(
                    Finding(
                        rule_id="consolidation-missing-action-name",
                        severity=Severity.ERROR,
                        message=(
                            f"Consolidated action {act_id!r} in trajectory {tid!r} step "
                            f"{step_id} never received a required action.name."
                        ),
                        trajectory_id=tid,
                        step_id=step_id,
                        action_id=act_id,
                        field_path="step.actions[].name",
                    )
                )

            ranked_trajectories.append(
                (
                    dag.first_seen_rank,
                    TrajectoryWithSteps(
                        session_id=dag.session_id,
                        trajectory_id=tid,
                        trajectory=trunk_traj,
                        steps=trunk_steps,
                    ),
                )
            )

            # 2c. Fold off-trunk displaced branches directly from their fork-node checkpoints.
            for my_branch_idx, (
                fork_event_id,
                suffix,
                branch_reason,
                parent_branch_idx,
            ) in enumerate(displaced_specs):
                parent_tid = branch_idx_to_tid[parent_branch_idx]
                if fork_event_id is not None:
                    fork_cp = checkpoints[fork_event_id]
                    pre_fork_step_count = len(fork_cp.steps)
                    child_state = _fork_fold_state(fork_cp)
                else:
                    pre_fork_step_count = 0
                    child_state = _FoldState()

                _fold_events_into_state(
                    child_state,
                    suffix,
                    in_suffix=True,
                    fork_event_ids=fork_event_ids,
                    checkpoints=checkpoints,
                    last_opened_step=dag_last_opened_step,
                )

                touched_steps = [
                    child_state.steps[idx0] for idx0 in sorted(child_state.touched_step_indices)
                ]
                if branch_reason is not None:
                    parent_reason = branch_reason
                elif len(touched_steps) == 1 and touched_steps[0].source == "agent":
                    parent_reason = "retry"
                else:
                    parent_reason = "rewind"

                counter_key = (parent_tid, parent_reason)
                next_k = branch_counters.get(counter_key, 0) + 1
                child_tid = f"{parent_tid}#{parent_reason}-{next_k}"
                while child_tid in used_trajectory_ids:
                    next_k += 1
                    child_tid = f"{parent_tid}#{parent_reason}-{next_k}"
                branch_counters[counter_key] = next_k
                used_trajectory_ids.add(child_tid)
                branch_idx_to_tid[my_branch_idx] = child_tid
                displaced_descendants.setdefault(tid, []).append(child_tid)

                child_folded_events = folded_events_by_traj.setdefault(child_tid, set())
                for item in suffix:
                    ev_id = item.record.event.event_id
                    owner_of_event[ev_id] = child_tid
                    child_folded_events.add(ev_id)

                has_pre_fork_steps = pre_fork_step_count > 0
                last_pre_fork_step_id: int | None = (
                    pre_fork_step_count if has_pre_fork_steps else None
                )

                built_cache: dict[int, tuple[Step, list[str]]] = {}

                def _get_child_step(
                    idx0: int,
                    *,
                    _state: _FoldState = child_state,
                    _pre_count: int = pre_fork_step_count,
                    _reason: str = parent_reason,
                    _cache: dict[int, tuple[Step, list[str]]] = built_cache,
                    _aliases: dict[str, str | None] = dag.aliases,
                    _pre_headers: set[str] = dag.pre_step_header_event_ids,
                    _owners: dict[str, str] = owner_of_event,
                ) -> tuple[Step, list[str]]:
                    cached = _cache.get(idx0)
                    if cached is not None:
                        return cached
                    draft = _state.steps[idx0]
                    orig_tid: str | None = None
                    orig_reason: str | None = None
                    if idx0 < _pre_count and draft.original_trajectory_id is None:
                        orig_tid = _owners[draft.opening_event_id]
                        orig_reason = _reason
                    built, missing = _build_step(
                        draft,
                        step_id=idx0 + 1,
                        original_trajectory_id=orig_tid,
                        original_trajectory_reason=orig_reason,
                    )
                    _resolve_header_compaction_refs(
                        (built,),
                        header_event_ids=_state.header_event_ids | _pre_headers,
                        aliases=_aliases,
                    )
                    res = (built, missing)
                    _cache[idx0] = res
                    return res

                parent_full_steps = full_steps_by_traj[parent_tid]
                parent_drafts = step_drafts_by_traj[parent_tid]
                step_drafts_by_traj[child_tid] = child_state.steps

                if not self_contained and fork_event_id is not None:
                    # Fast O(1)-per-unchanged-step prefix comparison via CoW _StepDraft identity,
                    # falling back to full build + comparison whenever either parent (late update)
                    # or child (mid-step fork) cloned and modified that step.
                    prefix_drop = 0
                    limit = min(len(parent_full_steps), len(child_state.steps))
                    while prefix_drop < limit:
                        if (
                            prefix_drop < pre_fork_step_count
                            and parent_drafts[prefix_drop] is child_state.steps[prefix_drop]
                        ):
                            prefix_drop += 1
                            continue
                        built_c, _ = _get_child_step(prefix_drop)
                        if _steps_equal_ignoring_provenance(
                            parent_full_steps[prefix_drop], built_c
                        ):
                            prefix_drop += 1
                        else:
                            break
                    emitted_steps = [
                        _get_child_step(idx0)[0]
                        for idx0 in range(prefix_drop, len(child_state.steps))
                    ]
                    parent_steps_excluded: bool | None = True if prefix_drop > 0 else None
                    if my_branch_idx in parent_branches_with_children:
                        child_full: list[Step] = []
                        for idx0 in range(len(child_state.steps)):
                            if (
                                idx0 < prefix_drop
                                and idx0 < pre_fork_step_count
                                and parent_drafts[idx0] is child_state.steps[idx0]
                            ):
                                child_full.append(parent_full_steps[idx0])
                            else:
                                child_full.append(_get_child_step(idx0)[0])
                        full_steps_by_traj[child_tid] = child_full
                else:
                    emitted_steps = [
                        _get_child_step(idx0)[0] for idx0 in range(len(child_state.steps))
                    ]
                    parent_steps_excluded = False if has_pre_fork_steps else None
                    if my_branch_idx in parent_branches_with_children:
                        full_steps_by_traj[child_tid] = emitted_steps

                child_fallback_start: str | None = None
                child_fallback_end: str | None = None
                if not emitted_steps:
                    suffix_timestamps = [item.record.event.timestamp for item in suffix]
                    fallback_pool = (
                        suffix_timestamps if suffix_timestamps else child_state.event_timestamps
                    )
                    for ts in fallback_pool:
                        child_fallback_start = _min_ts(child_fallback_start, ts)
                        child_fallback_end = _max_ts(child_fallback_end, ts)

                child_traj, child_has_agent_name, child_agent_missing_path = _build_trajectory(
                    child_base_patch,
                    is_displaced_child=True,
                    parent_trajectory_id=parent_tid,
                    parent_reason=parent_reason,
                    parent_event_id=fork_event_id,
                    parent_step_id=last_pre_fork_step_id if fork_event_id is not None else None,
                    parent_steps_excluded=parent_steps_excluded,
                    fallback_start_time=child_fallback_start,
                    fallback_end_time=child_fallback_end,
                )
                if not child_has_agent_name:
                    findings.append(
                        Finding(
                            rule_id="consolidation-missing-agent-name",
                            severity=Severity.ERROR,
                            message=(
                                f"Consolidated trajectory {child_tid!r} never received a required "
                                "agent.name."
                            ),
                            trajectory_id=child_tid,
                            field_path=child_agent_missing_path,
                        )
                    )
                for emitted_step in emitted_steps:
                    _, missing_acts = built_cache[emitted_step.step_id - 1]
                    for act_id in missing_acts:
                        findings.append(
                            Finding(
                                rule_id="consolidation-missing-action-name",
                                severity=Severity.ERROR,
                                message=(
                                    f"Consolidated action {act_id!r} in trajectory {child_tid!r} "
                                    f"step {emitted_step.step_id} never received a required "
                                    "action.name."
                                ),
                                trajectory_id=child_tid,
                                step_id=emitted_step.step_id,
                                action_id=act_id,
                                field_path="step.actions[].name",
                            )
                        )

                child_rank = rank_counter
                rank_counter += 1
                ranked_trajectories.append(
                    (
                        child_rank,
                        TrajectoryWithSteps(
                            session_id=dag.session_id,
                            trajectory_id=child_tid,
                            trajectory=child_traj,
                            steps=emitted_steps,
                        ),
                    )
                )

        # Re-target explicit child trajectories whose spawning `parent_action_id` or
        # `parent_event_id` was displaced off the declared `parent_trajectory_id` trunk
        # onto a finalized displaced branch (e.g. `main#retry-1`).
        native_actions_by_traj: dict[str, set[str]] = {}
        all_actions_by_traj: dict[str, set[str]] = {}
        native_events_by_traj: dict[str, set[str]] = {}
        all_events_by_traj: dict[str, set[str]] = {}
        for _, tws in ranked_trajectories:
            native_acts: set[str] = set()
            all_acts: set[str] = set()
            native_evs: set[str] = set()
            all_evs: set[str] = set()
            for step in tws.steps:
                is_native = step.original_trajectory_id is None
                for eid in step.event_ids:
                    all_evs.add(eid)
                    if is_native:
                        native_evs.add(eid)
                for act in step.actions:
                    all_acts.add(act.action_id)
                    if is_native:
                        native_acts.add(act.action_id)
                    for eid in act.event_ids:
                        all_evs.add(eid)
                        if is_native:
                            native_evs.add(eid)
            native_actions_by_traj[tws.trajectory_id] = native_acts
            all_actions_by_traj[tws.trajectory_id] = all_acts
            native_events_by_traj[tws.trajectory_id] = native_evs
            all_events_by_traj[tws.trajectory_id] = all_evs

        for _, tws in ranked_trajectories:
            if tws.trajectory_id not in explicit_traj_ids:
                continue
            declared_parent = tws.trajectory.parent_trajectory_id
            parent_aid = tws.trajectory.parent_action_id
            parent_eid = tws.trajectory.parent_event_id
            if declared_parent is None or (parent_aid is None and parent_eid is None):
                continue

            parent_dag = dags_by_id.get(declared_parent)
            is_non_step_parent_ev = False
            lookup_eid: str | None = parent_eid
            if (
                parent_eid is not None
                and parent_dag is not None
                and parent_eid not in all_events_by_traj.get(declared_parent, ())
            ):
                is_non_step_parent_ev, resolved_anchor = _resolve_non_step_anchor(
                    parent_dag, parent_eid
                )
                if is_non_step_parent_ev:
                    lookup_eid = resolved_anchor

            descendants = displaced_descendants.get(declared_parent, ())
            if descendants:
                retargeted_owner: str | None = None
                action_owned_by_declared = parent_aid is not None and (
                    parent_aid in all_actions_by_traj.get(declared_parent, ())
                )
                if parent_aid is not None and not action_owned_by_declared:
                    for cand_tid in descendants:
                        if parent_aid in native_actions_by_traj.get(cand_tid, ()):
                            retargeted_owner = cand_tid
                            break
                    if retargeted_owner is None:
                        for cand_tid in descendants:
                            if parent_aid in all_actions_by_traj.get(cand_tid, ()):
                                retargeted_owner = cand_tid
                                break

                if (
                    retargeted_owner is None
                    and not action_owned_by_declared
                    and lookup_eid is not None
                ):
                    event_owned_by_declared = lookup_eid in all_events_by_traj.get(
                        declared_parent, ()
                    ) or lookup_eid in folded_events_by_traj.get(declared_parent, ())
                    if not event_owned_by_declared:
                        for cand_tid in descendants:
                            if lookup_eid in native_events_by_traj.get(cand_tid, ()):
                                retargeted_owner = cand_tid
                                break
                        if retargeted_owner is None:
                            for cand_tid in descendants:
                                if lookup_eid in all_events_by_traj.get(cand_tid, ()):
                                    retargeted_owner = cand_tid
                                    break
                        if retargeted_owner is None:
                            for cand_tid in descendants:
                                if lookup_eid in folded_events_by_traj.get(cand_tid, ()):
                                    retargeted_owner = cand_tid
                                    break

                if retargeted_owner is not None:
                    tws.trajectory.parent_trajectory_id = retargeted_owner
                    tws.trajectory.model_fields_set.add("parent_trajectory_id")

            # Resolve parent_step_id for non-step parent_event_id ({trajectory} patch or
            # standalone branch alias) while preserving the original parent_event_id untouched.
            if (
                is_non_step_parent_ev
                and lookup_eid is not None
                and tws.trajectory.parent_step_id is None
            ):
                final_parent = tws.trajectory.parent_trajectory_id
                anchor_owner = event_owner_by_dag.get(declared_parent, {}).get(lookup_eid)
                if anchor_owner is not None and anchor_owner == final_parent:
                    resolved_step = last_opened_step_by_dag.get(declared_parent, {}).get(lookup_eid)
                    if resolved_step is not None:
                        tws.trajectory.parent_step_id = resolved_step
                        tws.trajectory.model_fields_set.add("parent_step_id")

        # ------------------------------------------------------------------
        # Phase 3: Deterministic ordering & delegation to hydration.hydrate()
        # ------------------------------------------------------------------
        ordered_sessions = [
            SessionRecord(session_id=sid, session=sessions_by_id[sid]) for sid in sessions_order
        ]
        ordered_trajectories = _order_trajectories_topologically(ranked_trajectories)

        raw_doc = AtifTrajectoriesDocument(
            meta=out_meta,
            sessions=ordered_sessions,
            trajectories=ordered_trajectories,
            extensions=[_deep_copy_model(ext) for ext in self._extensions],
            unknown_records=[_deep_copy_model(unk) for unk in self._unknown_records],
        )
        if self._meta_extra:
            raw_doc._meta_extra = _deep_copy_value(self._meta_extra)

        hydrated_doc = hydrate(raw_doc, recompute=False)
        self._findings = findings
        return hydrated_doc


def consolidate(
    records: AtifEventsDocument | Iterable[AtifRecord],
    *,
    self_contained: bool = False,
    create_time: str | None = None,
    truncation: None = None,
    on_finding: FindingCallback | None = None,
) -> AtifTrajectoriesDocument:
    """Consolidate an :class:`AtifEventsDocument` or stream of :data:`AtifRecord`s.

    Args:
        records: Loaded ``AtifEventsDocument`` or any iterable of ``AtifRecord`` instances.
        self_contained: Emit copied shared prefix steps instead of Delta Mode trimming.
        create_time: Optional RFC 3339 timestamp override for ``meta.create_time``.
        truncation: Reserved for Wave 2; any non-``None`` value raises :class:`NotImplementedError`.
        on_finding: Optional callback invoked once per emitted :class:`Finding` in deterministic
            order. ``Finding.line`` (when populated) is the 1-based fed-record sequence index
            within ``records``, which may differ from physical file lines on headerless streams
            or streams with dropped repeated ``meta`` records.
    """
    if truncation is not None:
        raise NotImplementedError("Phase 3 truncation is reserved for Wave 2")

    consolidator = StreamConsolidator()
    origin = None
    if isinstance(records, AtifEventsDocument):
        origin = records._origin
        consolidator.feed_all(records.to_records())
    else:
        consolidator.feed_all(records)

    result = consolidator.finalize(
        create_time=create_time,
        self_contained=self_contained,
        truncation=truncation,
    )
    if origin is not None:
        result._origin = origin
    if on_finding is not None:
        for finding in consolidator.findings:
            on_finding(finding)
    return result


__all__ = [
    "FindingCallback",
    "StreamConsolidator",
    "consolidate",
]

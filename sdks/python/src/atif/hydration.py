"""Pure, standalone, idempotent Phase 3 hydration for ATIF v2.0 ``trajectories`` documents.

Hydration populates purely derived structural fields (``step_count``, ``first_step_id``,
in-file lineage indices, ``ContentPart.type``, ``CanonicalAction.type`` including nested
``multi.actions``, compaction step ranges, and ``meta.manifest``) and fills summary/rollup
fields on both ``Trajectory`` (``status``, ``start_time``, ``end_time``, ``final_metrics``)
and ``Session`` (``start_time``, ``end_time``, ``final_metrics``) when absent — or
overwrites them when ``recompute=True`` (preserving existing explicit ``start_time``,
``end_time``, and ``final_metrics`` when no timestamps or metric-bearing steps/actions exist
to derive replacements from).

Key invariants:

- **Purity & zero aliasing**: Every returned document, trajectory, manifest entry, list,
  dict, and ``model_extra`` payload is a fresh unaliased copy. Caller inputs are never
  mutated. ``hydrate()``'s iterative deep cloner and depth-capped canonical walker
  (:data:`MAX_CANONICAL_DEPTH` = 64, matching the valid wire nesting cap) handle deep
  ``CanonicalMultiAction`` graphs (e.g. 500 levels) without ``RecursionError``; Pydantic
  serialization (``dumps()``) and recursive ``BaseModel.__eq__`` remain bounded by
  Python/Pydantic's recursion limit.
- **Non-renumbering**: Existing ``Step.step_id`` values are never modified, preserving
  ``parent_step_id``, compaction ranges, and external extension step references.
- **External-parent & cycle preservation**: When a trajectory's ``parent_trajectory_id``
  is absent from the file, its own ``parent_step_id``, ``ancestor_trajectory_ids``, and
  ``trajectory_depth`` are preserved verbatim; in-file descendants extend the anchor's
  ``ancestor_trajectory_ids`` when populated (and preserve their existing values verbatim
  when the anchor's ``ancestor_trajectory_ids`` is ``None``). Cyclic lineage chains preserve
  existing lineage fields verbatim. Existing ``child_trajectory_ids`` absent from the file
  are preserved (deduplicated, in original order) after sorted in-file children.
- **Cross-language arithmetic**: Float rollups (``total_cost_usd``, granular ``cost_usd``)
  use plain left-fold IEEE-754 addition (``total += x``), never Python 3.12's compensated
  ``sum()``. Timestamps are ordered via :func:`~atif.v2.primitives.ts_key` and original
  input strings are selected verbatim without reformatting.
"""

from __future__ import annotations

import copy
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from atif._optional import require_pydantic

require_pydantic("atif.hydration")

from pydantic import BaseModel  # noqa: E402

from atif.v2.canonical_actions import CanonicalAction  # noqa: E402
from atif.v2.documents import (  # noqa: E402
    DEFAULT_MAX_DELTA_DEPTH,
    AtifTrajectoriesDocument,
    TrajectoryWithSteps,
    _resolve_delta_steps_shallow,
)
from atif.v2.extensions import V1_EXTENSION_NAMESPACE  # noqa: E402
from atif.v2.models import (  # noqa: E402
    AgentMetadataPatch,
    ContentPart,
    DocumentManifest,
    FinalMetrics,
    GranularTokenUsage,
    ManifestTrajectory,
    ModelMetadata,
    OutputContentPart,
    Step,
    StepMetrics,
)
from atif.v2.primitives import ts_key  # noqa: E402
from atif.v2.records import (  # noqa: E402
    ExtensionRecord,
    ManifestTrajectoryRecord,
    SessionRecord,
    UnknownRecord,
)

MAX_CANONICAL_DEPTH = 64

_CONTENT_PART_PAYLOAD_KEYS: tuple[str, ...] = (
    "text",
    "reasoning",
    "data",
    "source",
    "action_id",
)
_KNOWN_CONTENT_PART_TYPES: frozenset[str] = frozenset(
    {"text", "reasoning", "data", "image", "audio", "video", "document", "action"}
)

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
_KNOWN_CANONICAL_ACTION_TYPES: frozenset[str] = frozenset({*_CANONICAL_SEMANTIC_KEYS, "mcp_tool"})

_TOKEN_FIELDS: tuple[tuple[str, str], ...] = (
    ("input_tokens", "total_input_tokens"),
    ("output_tokens", "total_output_tokens"),
    ("cache_read_tokens", "total_cache_read_tokens"),
    ("cache_write_tokens", "total_cache_write_tokens"),
    ("reasoning_tokens", "total_reasoning_tokens"),
)

_FAILED_STOP_REASONS: frozenset[str] = frozenset({"max_tokens", "errored", "timed_out", "refused"})
_IMMUTABLE_TYPES = (type(None), bool, int, float, str, bytes, Path)


def _safe_ts_key(value: str | None) -> int | None:
    """Return ``ts_key(value)`` or ``None`` if ``value`` is absent or unparseable."""
    if value is None:
        return None
    try:
        return ts_key(value)
    except ValueError:
        return None


def _left_fold_floats(values: Sequence[float]) -> float:
    """Plain IEEE-754 left-fold addition matching Go and JavaScript (never compensated ``sum``)."""
    total = float(values[0])
    for val in values[1:]:
        total += float(val)
    return total


def _deep_copy_value(value: Any) -> Any:
    """Iteratively deep-copy models, lists, dicts, sets, and tuples with zero cross-branch aliasing.

    Does not share copies when the input references the same mutable object in multiple places,
    and avoids Python's call-stack recursion limit so 500+ level nested ``CanonicalMultiAction``
    graphs copy cleanly. Self-referential Python reference cycles are handled gracefully via
    active-ancestor tracking.
    """
    if isinstance(value, _IMMUTABLE_TYPES):
        return value

    root_box: list[Any] = [None]
    active: dict[int, Any] = {}
    # Task variants:
    # - ("copy", target_container, slot_key, src_value)
    # - ("pop_active", src_id)
    # - ("finalize_tuple", target_container, slot_key, staging_list)
    # - ("finalize_set", target_container, slot_key, staging_list)
    stack: list[tuple[Any, ...]] = [("copy", root_box, 0, value)]

    while stack:
        task = stack.pop()
        op = task[0]
        if op == "pop_active":
            active.pop(task[1], None)
            continue
        if op == "finalize_tuple":
            _, target, slot, staging = task
            target[slot] = tuple(staging)
            continue
        if op == "finalize_set":
            _, target, slot, staging = task
            target[slot] = set(staging)
            continue

        _, target, slot, src = task
        if isinstance(src, _IMMUTABLE_TYPES):
            target[slot] = src
            continue

        src_id = id(src)
        if src_id in active:
            target[slot] = active[src_id]
            continue

        src_type = type(src)
        if src_type is list:
            cloned_list: list[Any] = [None] * len(src)
            target[slot] = cloned_list
            if src:
                active[src_id] = cloned_list
                stack.append(("pop_active", src_id))
                for idx in range(len(src) - 1, -1, -1):
                    stack.append(("copy", cloned_list, idx, src[idx]))
            continue

        if src_type is dict:
            cloned_dict: dict[Any, Any] = {}
            target[slot] = cloned_dict
            if src:
                active[src_id] = cloned_dict
                stack.append(("pop_active", src_id))
                items = list(src.items())
                for k, v in reversed(items):
                    copied_k = k if isinstance(k, _IMMUTABLE_TYPES) else _deep_copy_value(k)
                    stack.append(("copy", cloned_dict, copied_k, v))
            continue

        if src_type is tuple:
            staging_tuple: list[Any] = [None] * len(src)
            stack.append(("finalize_tuple", target, slot, staging_tuple))
            if src:
                active[src_id] = staging_tuple
                stack.append(("pop_active", src_id))
                for idx in range(len(src) - 1, -1, -1):
                    stack.append(("copy", staging_tuple, idx, src[idx]))
            continue

        if src_type is set:
            staging_set: list[Any] = [None] * len(src)
            stack.append(("finalize_set", target, slot, staging_set))
            if src:
                items_set = list(src)
                active[src_id] = staging_set
                stack.append(("pop_active", src_id))
                for idx in range(len(items_set) - 1, -1, -1):
                    stack.append(("copy", staging_set, idx, items_set[idx]))
            continue

        if isinstance(src, BaseModel):
            clone = src_type.__new__(src_type)
            clone_dict: dict[str, Any] = {}
            object.__setattr__(clone, "__dict__", clone_dict)
            object.__setattr__(clone, "__pydantic_fields_set__", set(src.__pydantic_fields_set__))

            src_extra = src.__pydantic_extra__
            clone_extra: dict[str, Any] | None = {} if src_extra is not None else None
            object.__setattr__(clone, "__pydantic_extra__", clone_extra)

            src_private = src.__pydantic_private__
            clone_private: dict[str, Any] | None = {} if src_private is not None else None
            object.__setattr__(clone, "__pydantic_private__", clone_private)

            target[slot] = clone
            active[src_id] = clone
            stack.append(("pop_active", src_id))

            if src_private and clone_private is not None:
                for pk, pv in reversed(list(src_private.items())):
                    stack.append(("copy", clone_private, pk, pv))
            if src_extra and clone_extra is not None:
                for ek, ev in reversed(list(src_extra.items())):
                    stack.append(("copy", clone_extra, ek, ev))
            for fk, fv in reversed(list(src.__dict__.items())):
                stack.append(("copy", clone_dict, fk, fv))
            continue

        target[slot] = copy.deepcopy(src)

    return root_box[0]


def _deep_copy_model[M: BaseModel](model: M) -> M:
    """Return an unaliased iterative deep copy of a Pydantic ``BaseModel``."""
    copied: M = _deep_copy_value(model)
    return copied


def _clone_trajectory_with_steps(
    entry: TrajectoryWithSteps,
) -> tuple[TrajectoryWithSteps, list[tuple[Step, Step]]]:
    """Deep-copy a ``TrajectoryWithSteps`` while remapping ``_step_envelopes`` cleanly."""
    new_trajectory = _deep_copy_model(entry.trajectory)
    step_pairs: list[tuple[Step, Step]] = []
    new_steps: list[Step] = []
    for old_step in entry.steps:
        new_step = _deep_copy_model(old_step)
        step_pairs.append((old_step, new_step))
        new_steps.append(new_step)

    cloned = TrajectoryWithSteps(
        session_id=entry.session_id,
        trajectory_id=entry.trajectory_id,
        trajectory=new_trajectory,
        steps=new_steps,
    )
    if entry._record_extra:
        cloned._record_extra = _deep_copy_value(entry._record_extra)
    for old_step, new_step in step_pairs:
        env = entry._step_envelopes.get(id(old_step))
        if env is not None and env[0] is old_step:
            _, step_session_id, step_extra = env
            cloned._register_step_envelope(
                new_step,
                session_id=step_session_id,
                extra=_deep_copy_value(step_extra) if step_extra else None,
            )
    return cloned, step_pairs


def _clear_default_list(model: BaseModel, field_name: str) -> None:
    """Reset a ``default_factory=list`` field to ``[]`` and omit it on ``exclude_none`` dumps."""
    setattr(model, field_name, [])
    model.model_fields_set.discard(field_name)


def _infer_content_part_type(part: ContentPart | OutputContentPart) -> str | None:
    """Infer ``ContentPart.type`` when missing or when a known v2.0 enum contradicts payload.

    Preserves unknown forward-compatible ``type`` values (including parts carrying ``model_extra``
    or future media ``source`` types) and preserves explicit ``type="document"`` regardless of
    ``source.media_type`` (``document`` is valid with any MIME type).
    """
    cur_type = part.type
    if cur_type and cur_type not in _KNOWN_CONTENT_PART_TYPES:
        return None
    present = [key for key in _CONTENT_PART_PAYLOAD_KEYS if getattr(part, key, None) is not None]
    if len(present) != 1:
        return None
    key = present[0]
    if key == "action_id":
        return "action"
    if key == "source":
        source = part.source
        if source is None:
            return None
        if cur_type == "document":
            return None
        media_type = source.media_type.lower()
        if media_type.startswith("image/"):
            return "image"
        if media_type.startswith("audio/"):
            return "audio"
        if media_type.startswith("video/"):
            return "video"
        return "document"
    return key


def _hydrate_content_parts(parts: Sequence[ContentPart | OutputContentPart]) -> None:
    for part in parts:
        inferred = _infer_content_part_type(part)
        if inferred is not None:
            part.type = inferred


def _hydrate_canonical_action(root: CanonicalAction) -> None:
    """Iteratively infer ``CanonicalAction.type`` including nested ``multi.actions``.

    Only updates ``type`` when missing (``None``/empty) or when it is a known v2.0 enum value
    that contradicts the populated variant payload, preserving unknown forward-compatible
    ``ATIF-v2.x`` discriminators untouched.
    """
    stack: list[tuple[CanonicalAction, int]] = [(root, 0)]
    visited: set[int] = set()

    while stack:
        current, depth = stack.pop()
        if depth > MAX_CANONICAL_DEPTH:
            continue
        cur_id = id(current)
        if cur_id in visited:
            continue
        visited.add(cur_id)

        cur_type = current.type
        if not cur_type or cur_type in _KNOWN_CANONICAL_ACTION_TYPES:
            present = [key for key in _CANONICAL_SEMANTIC_KEYS if getattr(current, key) is not None]
            if len(present) == 1:
                current.type = present[0]
            elif len(present) == 0 and current.mcp is not None and not current.model_extra:
                # Leave `type` untouched when `model_extra` carries unknown ATIF-v2.x variant keys.
                current.type = "mcp_tool"

        if depth < MAX_CANONICAL_DEPTH and current.multi is not None and current.multi.actions:
            for child in reversed(current.multi.actions):
                stack.append((child, depth + 1))


def _derive_trajectory_status(steps: Sequence[Step]) -> str:
    """Derive ``Trajectory.status`` from the final step's ``stop_reason`` per SPEC Phase 3.6."""
    if not steps:
        return "running"
    stop_reason = steps[-1].stop_reason
    if stop_reason == "completed":
        return "completed"
    if stop_reason == "cancelled":
        return "cancelled"
    if stop_reason == "context_limit":
        return "context_limit"
    if stop_reason in _FAILED_STOP_REASONS:
        return "failed"
    return "running"


def _derive_trajectory_start_time(steps: Sequence[Step]) -> str | None:
    """Select the earliest ``Step.start_time`` verbatim using nanosecond ``ts_key`` ordering."""
    best: str | None = None
    best_ns: int | None = None
    for step in steps:
        ts = step.start_time
        ns = _safe_ts_key(ts)
        if ts is not None and ns is not None and (best_ns is None or ns < best_ns):
            best = ts
            best_ns = ns
    return best


def _derive_trajectory_end_time(steps: Sequence[Step]) -> str | None:
    """Select the latest step or action timestamp verbatim using nanosecond ``ts_key`` ordering."""
    best: str | None = None
    best_ns: int | None = None
    for step in steps:
        for ts in (step.start_time, step.end_time):
            ns = _safe_ts_key(ts)
            if ts is not None and ns is not None and (best_ns is None or ns > best_ns):
                best = ts
                best_ns = ns
        for action in step.actions:
            for ts in (action.start_time, action.end_time):
                ns = _safe_ts_key(ts)
                if ts is not None and ns is not None and (best_ns is None or ns > best_ns):
                    best = ts
                    best_ns = ns
    return best


def _effective_start_time(entry: TrajectoryWithSteps, *, recompute: bool) -> str | None:
    """Return the post-hydration ``start_time`` of ``entry`` without mutating it."""
    derived = _derive_trajectory_start_time(entry.steps)
    if recompute:
        return derived if derived is not None else entry.trajectory.start_time
    if entry.trajectory.start_time is not None:
        return entry.trajectory.start_time
    return derived


def _step_own_llm_calls(step: Step) -> int:
    """Compute step-level LLM call count (excluding tool-internal ``Action.metrics``)."""
    if step.extensions is not None:
        v1_ext = step.extensions.get(V1_EXTENSION_NAMESPACE)
        if isinstance(v1_ext, dict):
            raw_count = v1_ext.get("llm_call_count")
            if type(raw_count) is int and raw_count >= 0:
                return raw_count

    if step.metrics is not None:
        return 1
    if step.source == "agent":
        has_model_content = any(
            part.type != "action" and part.action_id is None for part in step.content
        )
        return 1 if (has_model_content or step.stop_reason is not None) else 0
    return 0


def _step_llm_calls(step: Step) -> int:
    """Compute LLM call count for a single consolidated ``Step`` plus its ``Action.metrics``."""
    action_calls = sum(1 for action in step.actions if action.metrics is not None)
    return _step_own_llm_calls(step) + action_calls


def _rollup_token_totals(
    entries: Sequence[StepMetrics | GranularTokenUsage],
    *,
    use_total_prefix: bool,
) -> dict[str, int]:
    """Sum token counters across ``entries`` whenever at least one entry reports them.

    Valid ATIF v2.0 metrics always include ``input_tokens`` whenever
    ``cache_read_tokens`` or ``cache_write_tokens`` is set, and ``output_tokens``
    whenever ``reasoning_tokens`` is set, so plain integer addition preserves the
    inclusive-token invariant across ``Trajectory.final_metrics``,
    ``Session.final_metrics``, ``GranularTokenUsage``, and ``meta.manifest``.
    """
    out: dict[str, int] = {}
    for src_field, dst_field in _TOKEN_FIELDS:
        vals = [getattr(e, src_field) for e in entries if getattr(e, src_field) is not None]
        if vals:
            total = 0
            for v in vals:
                total += v
            out[dst_field if use_total_prefix else src_field] = total
    return out


def _rollup_granular(metrics_list: Sequence[StepMetrics]) -> list[GranularTokenUsage]:
    """Group ``GranularTokenUsage`` entries by ``(model_name, modality)`` in appearance order."""
    buckets: dict[tuple[str | None, str | None], list[GranularTokenUsage]] = {}
    for metrics in metrics_list:
        for item in metrics.granular:
            key = (item.model_name, item.modality)
            buckets.setdefault(key, []).append(item)

    result: list[GranularTokenUsage] = []
    for (model_name, modality), items in buckets.items():
        kwargs: dict[str, Any] = {}
        if model_name is not None:
            kwargs["model_name"] = model_name
        if modality is not None:
            kwargs["modality"] = modality
        kwargs.update(_rollup_token_totals(items, use_total_prefix=False))
        item_costs = [g.cost_usd for g in items if g.cost_usd is not None]
        if len(item_costs) == len(items):
            kwargs["cost_usd"] = _left_fold_floats(item_costs)
        result.append(GranularTokenUsage(**kwargs))
    return result


def _compute_final_metrics(
    steps: Sequence[Step],
    *,
    start_time: str | None,
    end_time: str | None,
) -> FinalMetrics | None:
    """Roll up ``FinalMetrics`` over ``steps`` (including tool-internal ``Action.metrics``).

    Returns ``None`` when no step or action in ``steps`` carries a ``metrics`` payload.
    """
    metrics_list: list[StepMetrics] = []
    has_unmetered_llm_step = False
    total_llm_calls = 0
    for step in steps:
        own_calls = _step_own_llm_calls(step)
        if step.metrics is not None:
            metrics_list.append(step.metrics)
        elif own_calls > 0:
            has_unmetered_llm_step = True
        action_calls = 0
        for action in step.actions:
            if action.metrics is not None:
                metrics_list.append(action.metrics)
                action_calls += 1
        total_llm_calls += own_calls + action_calls

    if not metrics_list:
        return None

    kwargs: dict[str, Any] = {
        "total_steps": len(steps),
        "total_llm_calls": total_llm_calls,
    }
    kwargs.update(_rollup_token_totals(metrics_list, use_total_prefix=True))

    costs = [m.cost_usd for m in metrics_list if m.cost_usd is not None]
    if not has_unmetered_llm_step and len(costs) == len(metrics_list):
        kwargs["total_cost_usd"] = _left_fold_floats(costs)
        cost_sources = {m.cost_source for m in metrics_list}
        if len(cost_sources) == 1:
            only_source = next(iter(cost_sources))
            if only_source is not None:
                kwargs["cost_source"] = only_source

    start_ns = _safe_ts_key(start_time)
    end_ns = _safe_ts_key(end_time)
    if start_ns is not None and end_ns is not None and end_ns >= start_ns:
        kwargs["total_duration_ms"] = (end_ns - start_ns) / 1e6

    granular = _rollup_granular(metrics_list)
    if granular:
        kwargs["granular"] = granular

    return FinalMetrics(**kwargs)


def _index_steps(steps: Sequence[Step]) -> tuple[dict[str, int], dict[str, int]]:
    """Build ``(event_id -> step_id, action_id -> step_id)`` inverted maps for ``steps``."""
    event_to_step: dict[str, int] = {}
    action_to_step: dict[str, int] = {}
    for step in steps:
        for eid in step.event_ids:
            event_to_step.setdefault(eid, step.step_id)
        for action in step.actions:
            action_to_step.setdefault(action.action_id, step.step_id)
            for eid in action.event_ids:
                event_to_step.setdefault(eid, step.step_id)
    return event_to_step, action_to_step


class TreeIndex:
    """Cycle-safe in-file lineage index over a sequence of :class:`TrajectoryWithSteps`."""

    def __init__(self, trajectories: Sequence[TrajectoryWithSteps]) -> None:
        unique_entries: list[TrajectoryWithSteps] = []
        self._by_id: dict[str, TrajectoryWithSteps] = {}
        self._order: dict[str, int] = {}
        self._children: dict[str, list[TrajectoryWithSteps]] = {}

        for entry in trajectories:
            tid = entry.trajectory_id
            if tid in self._by_id:
                continue
            self._order[tid] = len(unique_entries)
            unique_entries.append(entry)
            self._by_id[tid] = entry
            parent_id = entry.trajectory.parent_trajectory_id
            if parent_id is not None:
                self._children.setdefault(parent_id, []).append(entry)

        self._entries: tuple[TrajectoryWithSteps, ...] = tuple(unique_entries)
        self._step_indices: dict[str, tuple[dict[str, int], dict[str, int]]] = {}
        self._has_cycle: dict[str, bool] = {}
        self._depth: dict[str, int | None] = {}
        self._ancestors: dict[str, tuple[str, ...] | None] = {}
        self._precompute_lineage()

    def _precompute_lineage(self) -> None:
        """Compute ``_has_cycle`` and ``_depth`` in ``O(N)`` via iterative 3-color walks."""
        # 0 = unvisited, 1 = active path, 2 = finalized
        state: dict[str, int] = {}
        for start_entry in self._entries:
            start_id = start_entry.trajectory_id
            if state.get(start_id, 0) == 2:
                continue

            path: list[str] = []
            curr_id: str | None = start_id
            while curr_id is not None and state.get(curr_id, 0) == 0:
                state[curr_id] = 1
                path.append(curr_id)
                parent_id = self._by_id[curr_id].trajectory.parent_trajectory_id
                curr_id = parent_id if parent_id is not None and parent_id in self._by_id else None

            if curr_id is not None and (state.get(curr_id) == 1 or self._has_cycle[curr_id]):
                for node_id in path:
                    self._has_cycle[node_id] = True
                    self._depth[node_id] = None
                    self._ancestors[node_id] = None
                    state[node_id] = 2
                continue

            base_depth: int | None
            if curr_id is not None:
                base_depth = self._depth[curr_id]
            else:
                top_traj = self._by_id[path[-1]].trajectory
                if top_traj.parent_trajectory_id is None:
                    base_depth = -1
                elif top_traj.ancestor_trajectory_ids is not None:
                    base_depth = len(top_traj.ancestor_trajectory_ids) - 1
                else:
                    base_depth = None

            running_depth = base_depth
            for node_id in reversed(path):
                self._has_cycle[node_id] = False
                if running_depth is not None:
                    running_depth += 1
                self._depth[node_id] = running_depth
                state[node_id] = 2

    def _topological_order(self) -> list[TrajectoryWithSteps]:
        """Return indexed entries parents-first (BFS), with cyclic entries last in doc order."""
        queue: deque[TrajectoryWithSteps] = deque(
            entry
            for entry in self._entries
            if (
                entry.trajectory.parent_trajectory_id is None
                or entry.trajectory.parent_trajectory_id not in self._by_id
            )
        )
        ordered: list[TrajectoryWithSteps] = []
        seen: set[str] = set()
        while queue:
            current = queue.popleft()
            tid = current.trajectory_id
            if tid in seen:
                continue
            seen.add(tid)
            ordered.append(current)
            for child in self._children.get(tid, ()):
                if child.trajectory_id not in seen:
                    queue.append(child)
        if len(ordered) < len(self._entries):
            for entry in self._entries:
                if entry.trajectory_id not in seen:
                    ordered.append(entry)
        return ordered

    @classmethod
    def from_document(cls, doc: AtifTrajectoriesDocument) -> TreeIndex:
        """Build a :class:`TreeIndex` from an :class:`AtifTrajectoriesDocument`."""
        return cls(doc.trajectories)

    def __contains__(self, trajectory_id: object) -> bool:
        return isinstance(trajectory_id, str) and trajectory_id in self._by_id

    def __len__(self) -> int:
        return len(self._by_id)

    @property
    def trajectories(self) -> list[TrajectoryWithSteps]:
        """Return all indexed trajectories in encounter order."""
        return list(self._entries)

    @property
    def roots(self) -> list[TrajectoryWithSteps]:
        """Return all root trajectories (``parent_trajectory_id is None``)."""
        return [entry for entry in self._entries if entry.trajectory.parent_trajectory_id is None]

    def get(self, trajectory_id: str) -> TrajectoryWithSteps | None:
        """Return the :class:`TrajectoryWithSteps` matching ``trajectory_id``, or ``None``."""
        return self._by_id.get(trajectory_id)

    def doc_index_of(self, trajectory_id: str) -> int | None:
        """Return the 0-based first-encounter index for ``trajectory_id``, or ``None``."""
        return self._order.get(trajectory_id)

    def parent_of(self, trajectory_id: str) -> TrajectoryWithSteps | None:
        """Return the direct in-file parent trajectory, or ``None`` if root or external."""
        entry = self._by_id.get(trajectory_id)
        if entry is None:
            return None
        parent_id = entry.trajectory.parent_trajectory_id
        if parent_id is None:
            return None
        return self._by_id.get(parent_id)

    def children_of(self, trajectory_id: str) -> list[TrajectoryWithSteps]:
        """Return direct in-file child trajectories whose ``parent_trajectory_id`` matches."""
        return list(self._children.get(trajectory_id, ()))

    def has_cycle(self, trajectory_id: str) -> bool:
        """Return ``True`` if walking ``parent_trajectory_id`` from ``trajectory_id`` cycles."""
        return self._has_cycle.get(trajectory_id, False)

    def ancestors_of(self, trajectory_id: str) -> list[str] | None:
        """Return ``[root_id, ..., parent_id]``, ``[]`` for roots, or ``None`` if incomplete/cyclic.

        When the ``parent_trajectory_id`` chain leaves the file at an in-file anchor whose
        ``ancestor_trajectory_ids`` is populated, extends that anchor prefix for descendants.
        Returns ``None`` when ``trajectory_id`` is absent from the index, when the external-parent
        anchor has ``ancestor_trajectory_ids is None``, or when a cycle is encountered.
        """
        if trajectory_id not in self._by_id:
            return None
        if trajectory_id in self._ancestors:
            cached = self._ancestors[trajectory_id]
            return list(cached) if cached is not None else None
        if self._depth.get(trajectory_id) is None:
            self._ancestors[trajectory_id] = None
            return None

        chain: list[str] = []
        curr_id: str | None = trajectory_id
        base_ancestors: tuple[str, ...] = ()
        while curr_id is not None:
            if curr_id in self._ancestors:
                cached_curr = self._ancestors[curr_id]
                if cached_curr is None:
                    for nid in chain:
                        self._ancestors[nid] = None
                    return None
                base_ancestors = (*cached_curr, curr_id)
                break
            chain.append(curr_id)
            traj = self._by_id[curr_id].trajectory
            parent_id = traj.parent_trajectory_id
            if parent_id is None:
                base_ancestors = ()
                break
            if parent_id not in self._by_id:
                anchor = traj.ancestor_trajectory_ids
                if anchor is None:
                    for nid in chain:
                        self._ancestors[nid] = None
                    return None
                base_ancestors = tuple(anchor)
                break
            curr_id = parent_id

        running = base_ancestors
        for nid in reversed(chain):
            self._ancestors[nid] = running
            running = (*running, nid)
        result = self._ancestors[trajectory_id]
        return list(result) if result is not None else None

    def depth_of(self, trajectory_id: str) -> int | None:
        """Return 0-based tree depth, or ``None`` if ancestry is incomplete or hits a cycle."""
        return self._depth.get(trajectory_id)

    def _effective_step_maps(
        self, trajectory_id: str, *, max_depth: int = DEFAULT_MAX_DELTA_DEPTH
    ) -> tuple[dict[str, int], dict[str, int]]:
        """Return cached ``(event_to_step, action_to_step)`` including safe Delta prefix steps."""
        cached = self._step_indices.get(trajectory_id)
        if cached is not None:
            return cached

        entry = self._by_id.get(trajectory_id)
        if entry is None:
            return {}, {}

        event_to_step, action_to_step = _index_steps(entry.steps)

        # If this trajectory is a Delta child, also index omitted ancestor prefix steps without
        # failing on missing external parents or cyclic graphs.
        if entry.trajectory.parent_steps_excluded is True:
            try:
                prefix_steps = self._resolve_delta_steps_shallow(trajectory_id, max_depth=max_depth)
            except (KeyError, ValueError):
                prefix_steps = []
            for step in prefix_steps:
                for eid in step.event_ids:
                    event_to_step.setdefault(eid, step.step_id)
                for action in step.actions:
                    action_to_step.setdefault(action.action_id, step.step_id)
                    for eid in action.event_ids:
                        event_to_step.setdefault(eid, step.step_id)

        result = (event_to_step, action_to_step)
        self._step_indices[trajectory_id] = result
        return result

    def _resolve_delta_steps_shallow(
        self, trajectory_id: str, *, max_depth: int = DEFAULT_MAX_DELTA_DEPTH
    ) -> list[Step]:
        return _resolve_delta_steps_shallow(self._by_id, trajectory_id, max_depth=max_depth)

    def resolve_delta_steps(
        self,
        trajectory_id: str,
        *,
        max_depth: int = DEFAULT_MAX_DELTA_DEPTH,
    ) -> list[Step]:
        """Return unaliased deep copies of the full step list for ``trajectory_id``.

        Mirrors :meth:`~atif.v2.documents.AtifTrajectoriesDocument.resolve_delta_steps` using
        iterative deep copying so deeply nested ``CanonicalMultiAction`` trees cannot trigger
        ``RecursionError``.
        """
        resolved = self._resolve_delta_steps_shallow(trajectory_id, max_depth=max_depth)
        return [_deep_copy_model(step) for step in resolved]


def _resolve_parent_step_id(
    tree: TreeIndex,
    parent_id: str,
    *,
    parent_event_id: str | None,
    parent_action_id: str | None,
) -> int | None:
    if parent_event_id is None and parent_action_id is None:
        return None
    event_to_step, action_to_step = tree._effective_step_maps(parent_id)
    if parent_event_id is not None and parent_event_id in event_to_step:
        return event_to_step[parent_event_id]
    if parent_action_id is not None and parent_action_id in action_to_step:
        return action_to_step[parent_action_id]
    return None


def _resolve_compaction_ranges(
    entry: TrajectoryWithSteps,
    *,
    tree: TreeIndex | None,
) -> None:
    """Resolve ``CompactionInfo.{step_id_start, step_id_end}`` from ``event_id_*`` when found."""
    has_compaction = any(
        step.compaction is not None
        and (step.compaction.event_id_start is not None or step.compaction.event_id_end is not None)
        for step in entry.steps
    )
    if not has_compaction:
        return

    event_to_step, _ = _index_steps(entry.steps)
    if tree is not None and entry.trajectory.parent_steps_excluded is True:
        parent_id = entry.trajectory.parent_trajectory_id
        if parent_id is not None and parent_id in tree and not tree.has_cycle(parent_id):
            parent_events, _ = tree._effective_step_maps(parent_id)
            prefix_end = (
                entry.steps[0].step_id - 1
                if entry.steps
                else (
                    entry.trajectory.first_step_id - 1
                    if entry.trajectory.first_step_id is not None
                    else (entry.trajectory.parent_step_id or 0)
                )
            )
            for eid, sid in parent_events.items():
                if sid <= prefix_end:
                    event_to_step.setdefault(eid, sid)

    for step in entry.steps:
        comp = step.compaction
        if comp is None:
            continue
        if comp.event_id_start is not None and comp.event_id_start in event_to_step:
            comp.step_id_start = event_to_step[comp.event_id_start]
        if comp.event_id_end is not None and comp.event_id_end in event_to_step:
            comp.step_id_end = event_to_step[comp.event_id_end]


def _hydrate_entry_in_place(
    entry: TrajectoryWithSteps,
    *,
    tree: TreeIndex | None,
    recompute: bool,
) -> None:
    """Hydrate a freshly cloned ``TrajectoryWithSteps`` instance."""
    traj = entry.trajectory
    steps = entry.steps

    # 1. Purely derived discriminators on every ContentPart and CanonicalAction.
    for step in steps:
        _hydrate_content_parts(step.content)
        for action in step.actions:
            _hydrate_content_parts(action.output)
            if action.canonical is not None:
                _hydrate_canonical_action(action.canonical)

    # 2. Purely derived step counts & starting step_id (never renumbering step.step_id).
    traj.step_count = len(steps)
    traj.first_step_id = steps[0].step_id if steps else None

    # 3. In-file lineage indices (cycle-safe; preserves uncomputable external-parent fields and
    #    external child_trajectory_ids; runs before compaction so parent_step_id is finalized).
    tid = entry.trajectory_id
    parent_id = traj.parent_trajectory_id
    if tree is None:
        if parent_id is None:
            traj.ancestor_trajectory_ids = []
            traj.trajectory_depth = 0
    else:
        in_tree = tid in tree
        cyclic = (
            tree.has_cycle(tid)
            if in_tree
            else (parent_id is not None and parent_id in tree and tree.has_cycle(parent_id))
        )
        if not cyclic:
            if in_tree:
                ancestors = tree.ancestors_of(tid)
            elif parent_id is None:
                ancestors = []
            elif parent_id in tree:
                parent_ancestors = tree.ancestors_of(parent_id)
                ancestors = [*parent_ancestors, parent_id] if parent_ancestors is not None else None
            else:
                ancestors = None

            if ancestors is not None and (parent_id is None or parent_id in tree):
                traj.ancestor_trajectory_ids = list(ancestors)
                traj.trajectory_depth = len(ancestors)

            if parent_id is not None and parent_id in tree:
                resolved_parent_step = _resolve_parent_step_id(
                    tree,
                    parent_id,
                    parent_event_id=traj.parent_event_id,
                    parent_action_id=traj.parent_action_id,
                )
                if resolved_parent_step is not None:
                    traj.parent_step_id = resolved_parent_step

            direct_children = [
                child
                for child in tree.children_of(tid)
                if child.trajectory_id != tid and not tree.has_cycle(child.trajectory_id)
            ]
            in_file_child_ids: list[str] = []
            if direct_children:

                def _child_sort_key(child: TrajectoryWithSteps) -> tuple[int, int, int]:
                    eff_ts = _effective_start_time(child, recompute=recompute)
                    ns = _safe_ts_key(eff_ts)
                    doc_idx = tree.doc_index_of(child.trajectory_id)
                    order_idx = doc_idx if doc_idx is not None else 0
                    if ns is not None:
                        return (0, ns, order_idx)
                    return (1, 0, order_idx)

                sorted_children = sorted(direct_children, key=_child_sort_key)
                in_file_child_ids = [child.trajectory_id for child in sorted_children]

            external_child_ids: list[str] = []
            seen_external: set[str] = set()
            for existing_cid in traj.child_trajectory_ids:
                if (
                    existing_cid != tid
                    and existing_cid not in tree
                    and existing_cid not in seen_external
                ):
                    seen_external.add(existing_cid)
                    external_child_ids.append(existing_cid)

            combined_children = [*in_file_child_ids, *external_child_ids]
            if combined_children:
                traj.child_trajectory_ids = combined_children
            else:
                _clear_default_list(traj, "child_trajectory_ids")

    # 4. Purely derived compaction step_id_start / step_id_end from event_id_* when resolvable.
    _resolve_compaction_ranges(entry, tree=tree)

    # 5. Fill-if-absent (recompute=False) vs overwrite (recompute=True): status, times, metrics.
    if recompute or traj.status is None:
        traj.status = _derive_trajectory_status(steps)

    derived_start = _derive_trajectory_start_time(steps)
    if derived_start is not None and (recompute or traj.start_time is None):
        traj.start_time = derived_start

    derived_end = _derive_trajectory_end_time(steps)
    if derived_end is not None and (recompute or traj.end_time is None):
        traj.end_time = derived_end

    if recompute or traj.final_metrics is None:
        derived_metrics = _compute_final_metrics(
            steps,
            start_time=traj.start_time,
            end_time=traj.end_time,
        )
        if derived_metrics is not None:
            traj.final_metrics = derived_metrics


def _project_manifest_trajectory(entry: TrajectoryWithSteps) -> ManifestTrajectoryRecord:
    """Build the pinned lightweight ``meta.manifest.trajectories[]`` preview for ``entry``.

    Projects ``parent_trajectory_id``, ``parent_reason``, ``parent_step_id``,
    ``parent_steps_excluded``, ``agent{name, model{name}}``, ``status``, ``step_count``,
    ``first_step_id``, ``start_time``, and ``end_time`` with brand-new model instances.
    """
    traj = entry.trajectory
    manifest_agent: AgentMetadataPatch | None = None
    if traj.agent is not None:
        manifest_model = (
            ModelMetadata(name=traj.agent.model.name)
            if traj.agent.model is not None and traj.agent.model.name is not None
            else None
        )
        if traj.agent.name is not None or manifest_model is not None:
            manifest_agent = AgentMetadataPatch(name=traj.agent.name, model=manifest_model)

    preview = ManifestTrajectory(
        parent_trajectory_id=traj.parent_trajectory_id,
        parent_reason=traj.parent_reason,
        parent_step_id=traj.parent_step_id,
        parent_steps_excluded=traj.parent_steps_excluded,
        agent=manifest_agent,
        status=traj.status,
        step_count=traj.step_count,
        first_step_id=traj.first_step_id,
        start_time=traj.start_time,
        end_time=traj.end_time,
    )
    return ManifestTrajectoryRecord(
        session_id=entry.session_id,
        trajectory_id=entry.trajectory_id,
        trajectory=preview,
    )


def _build_manifest(
    sessions: Sequence[SessionRecord],
    trajectories: Sequence[TrajectoryWithSteps],
) -> DocumentManifest | None:
    """Build an unaliased ``DocumentManifest`` from hydrated body sessions and trajectories."""
    if not sessions and not trajectories:
        return None

    manifest_kwargs: dict[str, Any] = {}
    if sessions:
        manifest_kwargs["sessions"] = [_deep_copy_model(sess) for sess in sessions]
    if trajectories:
        manifest_kwargs["trajectories"] = [
            _project_manifest_trajectory(entry) for entry in trajectories
        ]
    return DocumentManifest(**manifest_kwargs)


def hydrate_trajectory(
    entry: TrajectoryWithSteps,
    *,
    tree: TreeIndex | None = None,
    recompute: bool = False,
) -> TrajectoryWithSteps:
    """Return a hydrated, unaliased deep copy of a single :class:`TrajectoryWithSteps`.

    Args:
        entry: Source trajectory bundle. Never mutated.
        tree: Optional in-file :class:`TreeIndex` enabling cross-trajectory lineage resolution
            (``parent_step_id``, ``ancestor_trajectory_ids``, ``child_trajectory_ids``,
            ``trajectory_depth``) and Delta prefix compaction range resolution. When ``None``,
            roots still receive ``ancestor_trajectory_ids=[]`` and ``trajectory_depth=0``,
            while non-root lineage fields and ``child_trajectory_ids`` are preserved verbatim.
        recompute: When ``False`` (default), fill ``status``, ``start_time``, ``end_time``, and
            ``final_metrics`` only when absent. When ``True``, overwrite those fields from the
            trajectory's steps while preserving existing explicit ``start_time``, ``end_time``,
            and ``final_metrics`` when no timestamps or metric-bearing steps/actions exist.
    """
    if not isinstance(entry, TrajectoryWithSteps):
        raise TypeError(f"Expected TrajectoryWithSteps, got {type(entry).__name__}")
    cloned, _ = _clone_trajectory_with_steps(entry)
    _hydrate_entry_in_place(cloned, tree=tree, recompute=recompute)
    return cloned


def hydrate(
    doc: AtifTrajectoriesDocument,
    *,
    recompute: bool = False,
) -> AtifTrajectoriesDocument:
    """Return a hydrated, unaliased deep copy of an :class:`AtifTrajectoriesDocument`.

    Preserves ``meta.schema_version``, ``meta.create_time``, ``meta.extensions``, unknown
    ``model_extra`` fields at every nesting level, envelope extras, per-step ``session_id``
    presence, interleaved ``_record_order``, ``extensions``, and ``unknown_records``.
    Never mutates ``doc`` or shares mutable sub-objects between input and output, across
    trajectories, or between body records and ``meta.manifest``.

    Args:
        doc: Source consolidated trajectories document. Never mutated.
        recompute: When ``False`` (default), fills ``Trajectory.{status, start_time, end_time,
            final_metrics}`` and ``Session.{start_time, end_time, final_metrics}`` only when
            absent. When ``True``, overwrites those fields from serialized steps/actions (native
            steps only for ``Session``) while preserving existing explicit ``start_time``,
            ``end_time``, and ``final_metrics`` when no timestamps or metric-bearing
            steps/actions exist to derive replacements from.
    """
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise TypeError(f"Expected AtifTrajectoriesDocument, got {type(doc).__name__}")

    new_meta = _deep_copy_model(doc.meta)

    session_map: dict[int, tuple[SessionRecord, SessionRecord]] = {}
    new_sessions: list[SessionRecord] = []
    for old_sess in doc.sessions:
        new_sess = _deep_copy_model(old_sess)
        new_sessions.append(new_sess)
        session_map[id(old_sess)] = (old_sess, new_sess)

    traj_map: dict[int, tuple[TrajectoryWithSteps, TrajectoryWithSteps]] = {}
    step_map: dict[tuple[int, int], tuple[Step, Step]] = {}
    new_trajectories: list[TrajectoryWithSteps] = []
    for old_tws in doc.trajectories:
        new_tws, step_pairs = _clone_trajectory_with_steps(old_tws)
        new_trajectories.append(new_tws)
        traj_map[id(old_tws)] = (old_tws, new_tws)
        for old_step, new_step in step_pairs:
            step_map[(id(old_tws), id(old_step))] = (old_step, new_step)

    ext_map: dict[int, tuple[ExtensionRecord, ExtensionRecord]] = {}
    new_extensions: list[ExtensionRecord] = []
    for old_ext in doc.extensions:
        new_ext = _deep_copy_model(old_ext)
        new_extensions.append(new_ext)
        ext_map[id(old_ext)] = (old_ext, new_ext)

    unk_map: dict[int, tuple[UnknownRecord, UnknownRecord]] = {}
    new_unknown: list[UnknownRecord] = []
    for old_unk in doc.unknown_records:
        new_unk = _deep_copy_model(old_unk)
        new_unknown.append(new_unk)
        unk_map[id(old_unk)] = (old_unk, new_unk)

    # Build the lineage index over the cloned trajectories and hydrate parents-first so zero-step
    # Delta parents finalize `parent_step_id` before any descendant caches `_effective_step_maps`.
    tree = TreeIndex(new_trajectories)
    hydrated_entry_ids: set[int] = set()
    for entry in tree._topological_order():
        _hydrate_entry_in_place(entry, tree=tree, recompute=recompute)
        hydrated_entry_ids.add(id(entry))
    for entry in new_trajectories:
        if id(entry) not in hydrated_entry_ids:
            _hydrate_entry_in_place(entry, tree=tree, recompute=recompute)

    # Hydrate existing SessionRecords over native steps (`original_trajectory_id is None`) only.
    trajs_by_session: dict[str, list[TrajectoryWithSteps]] = {}
    for entry in new_trajectories:
        if entry.session_id is not None:
            trajs_by_session.setdefault(entry.session_id, []).append(entry)

    for sess_rec in new_sessions:
        session = sess_rec.session
        sess_trajs = trajs_by_session.get(sess_rec.session_id, [])

        best_start: str | None = None
        best_start_ns: int | None = None
        best_end: str | None = None
        best_end_ns: int | None = None
        native_steps: list[Step] = []

        for entry in sess_trajs:
            t_start = entry.trajectory.start_time
            s_ns = _safe_ts_key(t_start)
            if (
                t_start is not None
                and s_ns is not None
                and (best_start_ns is None or s_ns < best_start_ns)
            ):
                best_start = t_start
                best_start_ns = s_ns

            t_end = entry.trajectory.end_time
            e_ns = _safe_ts_key(t_end)
            if (
                t_end is not None
                and e_ns is not None
                and (best_end_ns is None or e_ns > best_end_ns)
            ):
                best_end = t_end
                best_end_ns = e_ns

            for step in entry.steps:
                if step.original_trajectory_id is None:
                    native_steps.append(step)

        if best_start is not None and (recompute or session.start_time is None):
            session.start_time = best_start
        if best_end is not None and (recompute or session.end_time is None):
            session.end_time = best_end

        if recompute or session.final_metrics is None:
            derived_session_metrics = _compute_final_metrics(
                native_steps,
                start_time=session.start_time,
                end_time=session.end_time,
            )
            if derived_session_metrics is not None:
                session.final_metrics = derived_session_metrics

    # Always rebuild meta.manifest from the hydrated body records (unaliased copies).
    new_meta.manifest = _build_manifest(new_sessions, new_trajectories)

    hydrated = AtifTrajectoriesDocument(
        meta=new_meta,
        sessions=new_sessions,
        trajectories=new_trajectories,
        extensions=new_extensions,
        unknown_records=new_unknown,
    )
    hydrated._origin = doc._origin
    if doc._meta_extra:
        hydrated._meta_extra = _deep_copy_value(doc._meta_extra)

    if doc._can_replay_order():
        remapped_order: list[
            tuple[Literal["session", "trajectory", "step", "extension", "unknown"], Any]
        ] = []
        valid_order = True
        for kind, obj in doc._record_order:
            if kind == "session":
                pair = session_map.get(id(obj))
                if pair is None or pair[0] is not obj:
                    valid_order = False
                    break
                remapped_order.append(("session", pair[1]))
            elif kind == "trajectory":
                tpair = traj_map.get(id(obj))
                if tpair is None or tpair[0] is not obj:
                    valid_order = False
                    break
                remapped_order.append(("trajectory", tpair[1]))
            elif kind == "step":
                old_tws, old_step = obj
                tpair = traj_map.get(id(old_tws))
                spair = step_map.get((id(old_tws), id(old_step)))
                if (
                    tpair is None
                    or tpair[0] is not old_tws
                    or spair is None
                    or spair[0] is not old_step
                ):
                    valid_order = False
                    break
                remapped_order.append(("step", (tpair[1], spair[1])))
            elif kind == "extension":
                epair = ext_map.get(id(obj))
                if epair is not None and epair[0] is obj:
                    remapped_order.append(("extension", epair[1]))
            elif kind == "unknown":
                upair = unk_map.get(id(obj))
                if upair is not None and upair[0] is obj:
                    remapped_order.append(("unknown", upair[1]))
        if valid_order:
            hydrated._record_order = remapped_order

    return hydrated


__all__ = [
    "MAX_CANONICAL_DEPTH",
    "TreeIndex",
    "hydrate",
    "hydrate_trajectory",
]

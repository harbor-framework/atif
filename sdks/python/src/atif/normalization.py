"""Opt-in, action-scoped canonical action normalization protocol and pure helpers.

This module ships the :class:`ActionNormalizer` protocol, composition helpers,
:class:`BuiltinActionNormalizer` (backed by the SDK's shared zero-dependency cross-harness
rule table also used by :mod:`atif.adapters`), and the deterministic tool-name folding helper.

All normalization functions are **pure**: they return deep-cloned, unaliased models with
zero mutation of caller inputs and preserve ``model_extra``, ``model_fields_set``,
``_record_extra``, ``_step_envelopes``, ``_meta_extra``, ``_origin``, and
``_record_order``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any, Literal, Protocol, runtime_checkable

from atif._optional import require_pydantic

require_pydantic("atif.normalization")

from atif.hydration import (  # noqa: E402
    _clone_trajectory_with_steps,
    _deep_copy_model,
    _deep_copy_value,
    _hydrate_canonical_action,
)
from atif.v2.canonical_actions import CanonicalAction  # noqa: E402
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps  # noqa: E402
from atif.v2.models import Action, Step  # noqa: E402
from atif.v2.records import ExtensionRecord, SessionRecord, UnknownRecord  # noqa: E402

_SEPARATOR_RUN_RE = re.compile(r"[\s\-_./:\\]+")


@runtime_checkable
class ActionNormalizer(Protocol):
    """Protocol for pluggable :class:`~atif.v2.models.Action` → ``CanonicalAction`` mappers."""

    def normalize(self, action: Action) -> CanonicalAction | None:
        """Return a :class:`~atif.v2.canonical_actions.CanonicalAction` for ``action``, or ``None``.

        Implementations should treat ``action`` as read-only and return ``None`` when they
        do not recognize ``action`` so downstream normalizers in an
        :class:`ActionNormalizerChain` can run.
        """
        ...


class NoopActionNormalizer:
    """Default :class:`ActionNormalizer` that leaves every action un-normalized."""

    def normalize(self, action: Action) -> CanonicalAction | None:
        """Always return ``None``."""
        del action
        return None


class BuiltinActionNormalizer:
    """Built-in :class:`ActionNormalizer` backed by the SDK's shared cross-harness rule table.

    Wraps the same zero-dependency pure-dict rule engine used by :mod:`atif.adapters` so
    callers can run, compose, or override built-in canonicalization via
    :class:`ActionNormalizerChain`, :func:`normalize_document_actions`, or the
    ``normalizer=`` argument on :func:`atif.adapters.convert`.

    Note:
        Because :class:`~atif.v2.Action` has no top-level ``cwd`` or ``exit_code`` fields
        outside ``arguments``, passing ``normalizer=BuiltinActionNormalizer()`` to
        :func:`atif.adapters.convert` (which disables adapter-side canonicalization first)
        omits adapter-envelope ``cwd`` fallbacks and ``exit_code`` unless they appear in
        ``action.arguments``. When ``action.canonical.shell_command`` is already populated
        (for example, under ``normalize_document_actions(..., overwrite=True)``), its
        ``cwd`` and ``exit_code`` are carried forward. To preserve adapter-enriched fields
        alongside custom rules, convert with the default ``ConvertOptions(normalize=True)``
        and run :func:`normalize_document_actions` afterward.
    """

    def normalize(self, action: Action) -> CanonicalAction | None:
        """Return a normalized :class:`CanonicalAction` for ``action``, or ``None``."""
        from atif.adapters._common.canonical import canonicalize_action

        args = dict(action.arguments) if isinstance(action.arguments, Mapping) else None
        shell = action.canonical.shell_command if action.canonical is not None else None
        cwd = shell.cwd or "" if shell is not None else ""
        exit_code = shell.exit_code if shell is not None else None
        raw = canonicalize_action(action.name or "", args, cwd=cwd, exit_code=exit_code)
        if raw is None:
            return None
        return CanonicalAction.model_validate(raw)


class ActionNormalizerChain:
    """Composes an ordered sequence of :class:`ActionNormalizer` instances (first match wins)."""

    def __init__(self, normalizers: Iterable[ActionNormalizer] = ()) -> None:
        collected: list[ActionNormalizer] = []
        for normalizer in normalizers:
            if not isinstance(normalizer, ActionNormalizer):
                raise TypeError(f"Expected ActionNormalizer, got {type(normalizer).__name__}")
            collected.append(normalizer)
        self._normalizers: tuple[ActionNormalizer, ...] = tuple(collected)

    @property
    def normalizers(self) -> tuple[ActionNormalizer, ...]:
        """Return the immutable tuple of composed normalizers in evaluation order."""
        return self._normalizers

    def normalize(self, action: Action) -> CanonicalAction | None:
        """Return the first non-``None`` :class:`CanonicalAction` produced in chain order."""
        for normalizer in self._normalizers:
            result = normalizer.normalize(action)
            if result is not None:
                if not isinstance(result, CanonicalAction):
                    raise TypeError(
                        "ActionNormalizer.normalize() must return CanonicalAction or None, "
                        f"got {type(result).__name__}"
                    )
                return result
        return None


def fold_tool_name(name: str) -> str:
    """Deterministically normalize a raw tool or function name for matching.

    Normalization steps (idempotent and Unicode-safe):
    1. Apply Unicode ``NFKC`` normalization (e.g. full-width ASCII → standard ASCII).
    2. Strip leading and trailing whitespace.
    3. Apply full Unicode :meth:`str.casefold` (e.g. ``"Straße"`` → ``"strasse"``).
    4. Replace contiguous runs of whitespace and separator punctuation
       (``-``, ``_``, ``.``, ``/``, ``\\``, ``:``) with a single ASCII underscore ``"_"``.
    5. Strip leading and trailing ``"_"`` characters.
    """
    if not isinstance(name, str):
        raise TypeError(f"Expected str for tool name, got {type(name).__name__}")
    folded = unicodedata.normalize("NFKC", name).strip().casefold()
    return _SEPARATOR_RUN_RE.sub("_", folded).strip("_")


def _apply_normalizer_in_place(
    cloned_action: Action,
    normalizer: ActionNormalizer,
    *,
    overwrite: bool,
) -> None:
    """Apply ``normalizer`` to an already deep-cloned ``Action`` without aliasing."""
    if cloned_action.canonical is not None and not overwrite:
        return
    # Pass an isolated copy to the normalizer so a mutating implementation cannot corrupt
    # `cloned_action` when returning `None` or share mutable references with its return value.
    candidate = normalizer.normalize(_deep_copy_model(cloned_action))
    if candidate is None:
        return
    if not isinstance(candidate, CanonicalAction):
        raise TypeError(
            "ActionNormalizer.normalize() must return CanonicalAction or None, "
            f"got {type(candidate).__name__}"
        )
    canonical_copy = _deep_copy_model(candidate)
    _hydrate_canonical_action(canonical_copy)
    cloned_action.canonical = canonical_copy


def normalize_action(
    action: Action,
    normalizer: ActionNormalizer,
    *,
    overwrite: bool = False,
) -> Action:
    """Return an unaliased deep copy of ``action`` enriched with ``normalizer``.

    Never mutates ``action`` or modifies ``name``, ``arguments``, ``output``, or
    ``model_extra``. Re-runs :class:`CanonicalAction` ``type`` inference (including nested
    ``multi.actions``) whenever ``normalizer`` returns a :class:`CanonicalAction`.
    """
    if not isinstance(action, Action):
        raise TypeError(f"Expected Action, got {type(action).__name__}")
    if not isinstance(normalizer, ActionNormalizer):
        raise TypeError(f"Expected ActionNormalizer, got {type(normalizer).__name__}")
    cloned = _deep_copy_model(action)
    _apply_normalizer_in_place(cloned, normalizer, overwrite=overwrite)
    return cloned


def _normalize_cloned_entry_in_place(
    cloned: TrajectoryWithSteps,
    normalizer: ActionNormalizer,
    *,
    overwrite: bool,
) -> None:
    for step in cloned.steps:
        for action in step.actions:
            _apply_normalizer_in_place(action, normalizer, overwrite=overwrite)


def normalize_trajectory_actions(
    entry: TrajectoryWithSteps,
    normalizer: ActionNormalizer,
    *,
    overwrite: bool = False,
) -> TrajectoryWithSteps:
    """Return an unaliased deep copy of ``entry`` with every step's actions normalized.

    Preserves ``model_extra``, ``model_fields_set``, ``_record_extra``, and
    ``_step_envelopes`` without mutating ``entry``.
    """
    if not isinstance(entry, TrajectoryWithSteps):
        raise TypeError(f"Expected TrajectoryWithSteps, got {type(entry).__name__}")
    if not isinstance(normalizer, ActionNormalizer):
        raise TypeError(f"Expected ActionNormalizer, got {type(normalizer).__name__}")
    cloned, _ = _clone_trajectory_with_steps(entry)
    _normalize_cloned_entry_in_place(cloned, normalizer, overwrite=overwrite)
    return cloned


def normalize_document_actions(
    doc: AtifTrajectoriesDocument,
    normalizer: ActionNormalizer,
    *,
    overwrite: bool = False,
) -> AtifTrajectoriesDocument:
    """Return an unaliased deep copy of ``doc`` with every trajectory's actions normalized.

    Preserves ``meta``, ``sessions``, ``extensions``, ``unknown_records``, ``model_extra``,
    ``model_fields_set``, ``_origin``, ``_meta_extra``, ``_record_extra``,
    ``_step_envelopes``, and interleaved ``_record_order`` without mutating ``doc``.
    """
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise TypeError(f"Expected AtifTrajectoriesDocument, got {type(doc).__name__}")
    if not isinstance(normalizer, ActionNormalizer):
        raise TypeError(f"Expected ActionNormalizer, got {type(normalizer).__name__}")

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
        _normalize_cloned_entry_in_place(new_tws, normalizer, overwrite=overwrite)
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

    normalized_doc = AtifTrajectoriesDocument(
        meta=new_meta,
        sessions=new_sessions,
        trajectories=new_trajectories,
        extensions=new_extensions,
        unknown_records=new_unknown,
    )
    normalized_doc._origin = doc._origin
    if doc._meta_extra:
        normalized_doc._meta_extra = _deep_copy_value(doc._meta_extra)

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
            normalized_doc._record_order = remapped_order

    return normalized_doc


__all__ = [
    "ActionNormalizer",
    "ActionNormalizerChain",
    "BuiltinActionNormalizer",
    "NoopActionNormalizer",
    "fold_tool_name",
    "normalize_action",
    "normalize_document_actions",
    "normalize_trajectory_actions",
]

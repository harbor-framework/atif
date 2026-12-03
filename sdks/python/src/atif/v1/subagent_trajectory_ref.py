"""Subagent trajectory reference model for ATIF trajectories."""

from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

from pydantic import BaseModel, Field, ValidationInfo, model_validator

_PRE_V1_7_SCHEMA_VERSIONS: frozenset[str] = frozenset(
    {
        "ATIF-v1.0",
        "ATIF-v1.1",
        "ATIF-v1.2",
        "ATIF-v1.3",
        "ATIF-v1.4",
        "ATIF-v1.5",
        "ATIF-v1.6",
    }
)

# Active enclosing Trajectory.schema_version during model validation so
# ATIF-v1.0..v1.6 documents can load legacy session_id-only subagent refs
# without relaxing standalone SubagentTrajectoryRef or ATIF-v1.7+ validation.
_ACTIVE_V1_SCHEMA_VERSION: ContextVar[str | None] = ContextVar(
    "_atif_v1_active_schema_version",
    default=None,
)


class SubagentTrajectoryRef(BaseModel):
    """Reference to a delegated subagent trajectory.

    A subagent reference is resolved by one of two mechanisms:

    1. **Embedded form** — set `trajectory_id` to match the
       `Trajectory.trajectory_id` of an entry in the parent's
       `subagent_trajectories` array.
    2. **File-ref form** — set `trajectory_path` to the location
       (file path, S3 URL, etc.) of an external trajectory file.

    These two mechanisms are the only resolution keys. `session_id`, when
    present on the ref, is **informational only**: it records the run
    identity of the delegated subagent for debug / correlation / cross-
    trajectory search purposes, and MUST NOT be used as a matching key
    (it is run-scoped and MAY collide across siblings — see
    `Trajectory.session_id`). A ref therefore MUST set at least one of
    `trajectory_id` or `trajectory_path`; `session_id` alone is not a
    resolvable reference.
    """

    trajectory_id: str | None = Field(
        default=None,
        description=(
            "Canonical identifier of the delegated subagent trajectory. "
            "Matches `Trajectory.trajectory_id` of an entry in the parent's "
            "`subagent_trajectories` array and is the resolution key for "
            "embedded references. Added in ATIF-v1.7 to provide a document-"
            "unique matching key without overloading `session_id`."
        ),
    )
    session_id: str | None = Field(
        default=None,
        description=(
            "Run identity of the delegated subagent trajectory. Informational "
            "only: recorded so consumers can correlate this ref back to the "
            "subagent's run for debug / search / display purposes. Run-scoped "
            "(see `Trajectory.session_id`) and therefore NOT a valid "
            "resolution key — consumers MUST resolve via `trajectory_id` "
            "(embedded) or `trajectory_path` (external file)."
        ),
    )
    trajectory_path: str | None = Field(
        default=None,
        description=(
            "Location of the complete subagent trajectory as an external "
            "file (file path, S3 URL, database reference, etc.). Resolution "
            "key for file-ref references. When both `trajectory_id` and "
            "`trajectory_path` are set, consumers MAY choose either; "
            "typically `trajectory_id` is preferred when the embedded "
            "trajectory is available in-memory."
        ),
    )
    extra: dict[str, Any] | None = Field(
        default=None,
        description="Custom metadata about the subagent execution",
    )

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def validate_is_resolvable(self, info: ValidationInfo) -> "SubagentTrajectoryRef":
        """A ref must be resolvable: set `trajectory_id` or `trajectory_path`.

        `session_id` alone is not sufficient in ATIF-v1.7+ because it is
        run-scoped and MAY collide across siblings (see `Trajectory.session_id`),
        so it cannot unambiguously identify which subagent trajectory a ref
        points at. For historical `ATIF-v1.0`..`ATIF-v1.6` documents (where
        `trajectory_id` did not yet exist), a non-empty `session_id` is
        accepted when validated inside a pre-v1.7 `Trajectory` or with
        `context={"atif_v1_schema_version": "ATIF-v1.6"}`.
        """
        if self.trajectory_id is None and self.trajectory_path is None:
            active_version = _ACTIVE_V1_SCHEMA_VERSION.get()
            if active_version is None and isinstance(info.context, Mapping):
                ctx_version = info.context.get("atif_v1_schema_version")
                if isinstance(ctx_version, str):
                    active_version = ctx_version
            if (
                active_version in _PRE_V1_7_SCHEMA_VERSIONS
                and isinstance(self.session_id, str)
                and len(self.session_id) > 0
            ):
                return self
            raise ValueError(
                "SubagentTrajectoryRef must be resolvable: set either "
                "`trajectory_id` (for embedded references) or "
                "`trajectory_path` (for external-file references). "
                "`session_id` alone is not a resolution key — it is "
                "run-scoped and may collide across siblings."
            )
        return self

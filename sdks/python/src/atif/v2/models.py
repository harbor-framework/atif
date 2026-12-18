"""ATIF v2.0 core wire models matching ``common-defs.schema.json`` and ``atif-record.schema.json``.

Paired streaming vs. consolidated schemas (``ContentPartEvent``/``ContentPart``,
``ActionEvent``/``Action``, ``StepEvent``/``Step``, ``AgentMetadataPatch``/``AgentMetadata``,
``TrajectoryPatch``/``ManifestTrajectory``/``Trajectory``) compose disjoint private field
mixins ordered so Pydantic's reverse-MRO field collection preserves exact specification order
(IDs and ``type`` discriminators first).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field, field_validator, model_validator

from atif.v2.canonical_actions import CanonicalAction, _rebuild_canonical_models
from atif.v2.primitives import (
    V2_SCHEMA_VERSION_RE,
    ActionExecutor,
    ActionType,
    ApprovalAuthority,
    ApprovalDecision,
    ArdUrn,
    CompactionBoundary,
    CompactionTrigger,
    ContentPartType,
    CostSource,
    DocumentType,
    EventBranchReason,
    Extensions,
    JsonObject,
    McpTransport,
    Modality,
    OutputContentPartType,
    ReasoningEffort,
    RedactionReason,
    RedactionStrategy,
    Role,
    Sha256Urn,
    StepSource,
    StopReason,
    Timestamp,
    TrajectoryLineageReason,
    TrajectoryStatus,
    TruncationStrategy,
    VcsSystem,
    WireInt,
    WireIntList,
    WireModel,
)

if TYPE_CHECKING:
    from atif.v2.records import ManifestTrajectoryRecord, SessionRecord


class Principal(WireModel):
    """Minimal caller or actor identity attached to sessions and trajectories."""

    identifier: Annotated[str | None, Role.IDENTITY] = None
    extensions: Extensions | None = None


class ErrorInfo(WireModel):
    """Structured error payload shared by trajectories, steps, and actions."""

    code: Annotated[str | None, Role.METADATA] = None
    message: Annotated[str | None, Role.CONTENT] = None
    extensions: Extensions | None = None


class BlobReference(WireModel):
    """Content-addressed or URI-located external blob pointer."""

    digest: Annotated[Sha256Urn | None, Role.IDENTITY] = None
    uri: Annotated[str | None, Role.CONTENT] = None
    media_type: Annotated[str, Role.METADATA]
    size_bytes: WireInt | None = None
    filename: Annotated[str | None, Role.CONTENT] = None


class TruncationInfo(WireModel):
    """Local inline truncation metadata for a single field on its owning entity."""

    original_bytes: WireInt | None = None
    strategy: Annotated[TruncationStrategy | None, Role.METADATA] = None
    blob: BlobReference | None = None
    extensions: Extensions | None = None


class RedactionInfo(WireModel):
    """Single redaction intervention recorded for a field."""

    strategy: Annotated[RedactionStrategy | None, Role.METADATA] = None
    reason: Annotated[RedactionReason | None, Role.METADATA] = None
    code: Annotated[str | None, Role.METADATA] = None
    count: WireInt | None = None
    extensions: Extensions | None = None


class FieldModification(WireModel):
    """Local modification metadata (truncation, redactions, extensions) for a single field."""

    truncation: TruncationInfo | None = None
    redactions: list[RedactionInfo] | None = None
    extensions: Extensions | None = None


ModifiedFieldsMap = dict[str, FieldModification]


class MediaSource(BlobReference):
    """Multimodal media attachment source extending :class:`BlobReference` with duration."""

    duration_sec: float | None = None


class ReasoningContent(WireModel):
    """Chain-of-thought reasoning block (verbatim, summarized, or provider-redacted)."""

    text: Annotated[str | None, Role.CONTENT] = None
    summarized: bool | None = None
    signature: Annotated[str | None, Role.CONTENT] = None


class _ContentPartTypeRequired(WireModel):
    type: Annotated[ContentPartType, Role.IDENTITY]


class _ContentPartTypeOptional(WireModel):
    type: Annotated[ContentPartType | None, Role.IDENTITY] = None


class _ContentPartTailMixin(WireModel):
    text: Annotated[str | None, Role.CONTENT] = None
    reasoning: ReasoningContent | None = None
    data: JsonObject | None = None
    source: MediaSource | None = None
    action_id: Annotated[str | None, Role.IDENTITY] = None
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class ContentPart(_ContentPartTailMixin, _ContentPartTypeRequired):
    """Consolidated multimodal content block (``type`` required)."""


class ContentPartEvent(_ContentPartTailMixin, _ContentPartTypeOptional):
    """Streaming multimodal content block inside an ``events`` stream (``type`` optional)."""


class _OutputContentPartTypeRequired(WireModel):
    type: Annotated[OutputContentPartType, Role.IDENTITY]


class _OutputContentPartTypeOptional(WireModel):
    type: Annotated[OutputContentPartType | None, Role.IDENTITY] = None


class _OutputContentPartTailMixin(WireModel):
    text: Annotated[str | None, Role.CONTENT] = None
    reasoning: ReasoningContent | None = None
    data: JsonObject | None = None
    source: MediaSource | None = None
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class OutputContentPart(_OutputContentPartTailMixin, _OutputContentPartTypeRequired):
    """Consolidated ``Action.output`` block (excludes ``action`` parts; ``type`` required)."""


class OutputContentPartEvent(_OutputContentPartTailMixin, _OutputContentPartTypeOptional):
    """Streaming ``Action.output`` content block (excludes ``action`` parts; ``type`` optional)."""


class Citation(WireModel):
    """Cited source or grounding reference returned for a step."""

    uri: Annotated[str | None, Role.CONTENT] = None
    title: Annotated[str | None, Role.CONTENT] = None
    cited_text: Annotated[str | None, Role.CONTENT] = None
    extensions: Extensions | None = None


class CompactionInfo(WireModel):
    """In-trajectory context compaction, truncation, or injection metadata."""

    trigger: Annotated[CompactionTrigger | None, Role.METADATA] = None
    boundary: Annotated[CompactionBoundary | None, Role.METADATA] = None
    event_id_start: Annotated[str | None, Role.IDENTITY] = None
    event_id_end: Annotated[str | None, Role.IDENTITY] = None
    step_id_start: WireInt | None = None
    step_id_end: WireInt | None = None
    summary: Annotated[str | None, Role.CONTENT] = None
    tokens_before: WireInt | None = None
    tokens_after: WireInt | None = None
    compaction_trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    extensions: Extensions | None = None


class GranularTokenUsage(WireModel):
    """Per-model and/or per-modality token and cost breakdown."""

    model_name: Annotated[str | None, Role.METADATA] = None
    modality: Annotated[Modality | None, Role.METADATA] = None
    input_tokens: WireInt | None = None
    output_tokens: WireInt | None = None
    cache_read_tokens: WireInt | None = None
    cache_write_tokens: WireInt | None = None
    reasoning_tokens: WireInt | None = None
    cost_usd: float | None = None


class StepMetrics(WireModel):
    """Token, cost, latency, and RL token-ID metrics for a single step or internal action call."""

    input_tokens: WireInt | None = None
    output_tokens: WireInt | None = None
    cache_read_tokens: WireInt | None = None
    cache_write_tokens: WireInt | None = None
    reasoning_tokens: WireInt | None = None
    cost_usd: float | None = None
    cost_source: Annotated[CostSource | None, Role.METADATA] = None
    retry_count: WireInt | None = None
    time_to_first_token_ms: float | None = None
    duration_ms: float | None = None
    response_id: Annotated[str | None, Role.IDENTITY] = None
    prompt_token_ids: WireIntList = Field(default_factory=list)
    completion_token_ids: WireIntList = Field(default_factory=list)
    logprobs: list[float] = Field(default_factory=list)
    granular: list[GranularTokenUsage] = Field(default_factory=list)
    extensions: Extensions | None = None


class FinalMetrics(WireModel):
    """Aggregated token, cost, step, LLM-call, and duration rollup."""

    total_input_tokens: WireInt | None = None
    total_output_tokens: WireInt | None = None
    total_cache_read_tokens: WireInt | None = None
    total_cache_write_tokens: WireInt | None = None
    total_reasoning_tokens: WireInt | None = None
    total_cost_usd: float | None = None
    cost_source: Annotated[CostSource | None, Role.METADATA] = None
    total_steps: WireInt | None = None
    total_llm_calls: WireInt | None = None
    total_duration_ms: float | None = None
    granular: list[GranularTokenUsage] = Field(default_factory=list)
    extensions: Extensions | None = None


class ModelMetadata(WireModel):
    """LLM model configuration and inference parameter metadata."""

    name: Annotated[str | None, Role.METADATA] = None
    provider: Annotated[str | None, Role.METADATA] = None
    version: Annotated[str | None, Role.METADATA] = None
    reasoning_effort: Annotated[ReasoningEffort | None, Role.METADATA] = None
    reasoning_budget: float | None = None
    context_window_tokens: WireInt | None = None
    supported_modalities: Annotated[list[Modality], Role.METADATA] = Field(default_factory=list)
    parameters: JsonObject | None = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    extensions: Extensions | None = None


class SkillDefinition(WireModel):
    """Registered skill catalog entry on :class:`AgentMetadata`."""

    name: Annotated[str, Role.METADATA]
    description: Annotated[str | None, Role.CONTENT] = None
    version: Annotated[str | None, Role.METADATA] = None
    uri: Annotated[str | None, Role.CONTENT] = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    type: Annotated[str | None, Role.METADATA] = None
    source: BlobReference | None = None
    extensions: Extensions | None = None


class McpServerDefinition(WireModel):
    """Registered MCP server catalog entry on :class:`AgentMetadata`."""

    name: Annotated[str, Role.METADATA]
    transport: Annotated[McpTransport | None, Role.METADATA] = None
    uri: Annotated[str | None, Role.CONTENT] = None
    command: Annotated[str | None, Role.CONTENT] = None
    args: Annotated[list[str], Role.CONTENT] = Field(default_factory=list)
    version: Annotated[str | None, Role.METADATA] = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    tools: Annotated[list[str], Role.METADATA] = Field(default_factory=list)
    extensions: Extensions | None = None


class SubagentDefinition(WireModel):
    """Registered subagent catalog entry on :class:`AgentMetadata`."""

    name: Annotated[str, Role.METADATA]
    description: Annotated[str | None, Role.CONTENT] = None
    model_name: Annotated[str | None, Role.METADATA] = None
    system_instructions: Annotated[str | None, Role.CONTENT] = None
    allowed_tools: Annotated[list[str], Role.METADATA] = Field(default_factory=list)
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class ToolDefinition(WireModel):
    """Provider-neutral MCP-aligned tool definition."""

    name: Annotated[str, Role.METADATA]
    title: Annotated[str | None, Role.CONTENT] = None
    description: Annotated[str | None, Role.CONTENT] = None
    input_schema: JsonObject | None = None
    output_schema: JsonObject | None = None
    annotations: JsonObject | None = None
    executor: Annotated[ActionExecutor | None, Role.METADATA] = None
    mcp_server: Annotated[str | None, Role.METADATA] = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    extensions: Extensions | None = None


class _AgentNameRequired(WireModel):
    name: Annotated[str, Role.METADATA]


class _AgentNameOptional(WireModel):
    name: Annotated[str | None, Role.METADATA] = None


class _AgentMetadataTailMixin(WireModel):
    version: Annotated[str | None, Role.METADATA] = None
    role: Annotated[str | None, Role.METADATA] = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    model: ModelMetadata | None = None
    system_instructions: Annotated[str | None, Role.CONTENT] = None
    skills: list[SkillDefinition] = Field(default_factory=list)
    mcp_servers: list[McpServerDefinition] = Field(default_factory=list)
    subagents: list[SubagentDefinition] = Field(default_factory=list)
    tools: list[ToolDefinition] = Field(default_factory=list)
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class AgentMetadata(_AgentMetadataTailMixin, _AgentNameRequired):
    """Full consolidated agent harness and model metadata (``name`` required)."""


class AgentMetadataPatch(_AgentMetadataTailMixin, _AgentNameOptional):
    """Partial agent metadata used inside streaming patches and ``meta.manifest`` previews."""


class SandboxConfig(WireModel):
    """Runtime sandbox isolation metadata (schema/proto alias: ``SandboxMetadata``)."""

    type: Annotated[str | None, Role.METADATA] = None
    image: Annotated[str | None, Role.METADATA] = None
    network_restricted: bool | None = None
    filesystem_restricted: bool | None = None
    writable_roots: Annotated[list[str], Role.CONTENT] = Field(default_factory=list)
    approval_mode: Annotated[str | None, Role.METADATA] = None
    extensions: Extensions | None = None


SandboxMetadata = SandboxConfig


class VcsInfo(WireModel):
    """Version-control repository metadata (schema/proto alias: ``VcsMetadata``)."""

    system: Annotated[VcsSystem | None, Role.METADATA] = None
    repo_uri: Annotated[str | None, Role.CONTENT] = None
    root_dir: Annotated[str | None, Role.CONTENT] = None
    branch: Annotated[str | None, Role.METADATA] = None
    commit: Annotated[str | None, Role.METADATA] = None
    dirty: bool | None = None
    diff: BlobReference | None = None
    extensions: Extensions | None = None


VcsMetadata = VcsInfo


class EnvironmentDefinition(WireModel):
    """Runtime execution environment / workspace definition."""

    name: Annotated[str | None, Role.METADATA] = None
    os: Annotated[str | None, Role.METADATA] = None
    os_version: Annotated[str | None, Role.METADATA] = None
    arch: Annotated[str | None, Role.METADATA] = None
    cwd: Annotated[str | None, Role.CONTENT] = None
    shell: Annotated[str | None, Role.METADATA] = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    sandbox: SandboxConfig | None = None
    vcs: VcsInfo | None = None
    extensions: Extensions | None = None


class ApprovalInfo(WireModel):
    """Human, agent, or policy approval decision attached to an action."""

    decision: Annotated[ApprovalDecision, Role.METADATA]
    authority: Annotated[ApprovalAuthority, Role.METADATA]
    reason: Annotated[str | None, Role.CONTENT] = None
    reviewer: Annotated[str | None, Role.CONTENT] = None
    decision_time: Annotated[Timestamp | None, Role.METADATA] = None
    extensions: Extensions | None = None


class EventBranch(WireModel):
    """Explicit rewind, retry, or rollback branch pointer on a :class:`TrajectoryEvent`."""

    after_event_id: Annotated[str | None, Role.IDENTITY] = None
    reason: Annotated[EventBranchReason | None, Role.METADATA] = None


class ExtensionPayload(WireModel):
    """Namespaced JSON object payload carried by standalone ``extension`` records."""

    namespace: Annotated[str, Role.IDENTITY]
    data: JsonObject


class DocumentManifest(WireModel):
    """Optional head-of-file directory preview of sessions and trajectories."""

    sessions: list[SessionRecord] = Field(default_factory=list)
    trajectories: list[ManifestTrajectoryRecord] = Field(default_factory=list)


class DocumentMeta(WireModel):
    """Line-1 ``meta`` payload declaring wire version, document mode, and optional manifest."""

    schema_version: Annotated[str, Role.IDENTITY] = "ATIF-v2.0"
    document_type: Annotated[DocumentType, Role.IDENTITY]
    create_time: Annotated[Timestamp | None, Role.METADATA] = None
    manifest: DocumentManifest | None = None
    extensions: Extensions | None = None

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: str) -> str:
        if not V2_SCHEMA_VERSION_RE.match(value):
            raise ValueError(
                f"Unsupported ATIF schema_version {value!r}; expected 'ATIF-v2.<minor>'."
            )
        return value


class Session(WireModel):
    """Consolidated session metadata grouping one or more trajectories."""

    title: Annotated[str | None, Role.CONTENT] = None
    principal: Principal | None = None
    start_time: Annotated[Timestamp | None, Role.METADATA] = None
    end_time: Annotated[Timestamp | None, Role.METADATA] = None
    final_metrics: FinalMetrics | None = None
    tags: Annotated[list[str], Role.METADATA] = Field(default_factory=list)
    extensions: Extensions | None = None


class SessionPatch(WireModel):
    """Streaming session metadata patch carried inside an ``EventRecord``."""

    title: Annotated[str | None, Role.CONTENT] = None
    principal: Principal | None = None
    tags: Annotated[list[str], Role.METADATA] = Field(default_factory=list)
    final_metrics: FinalMetrics | None = None
    extensions: Extensions | None = None


class _TrajectoryLineageHeadMixin(WireModel):
    parent_trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    parent_reason: Annotated[TrajectoryLineageReason | None, Role.METADATA] = None
    parent_event_id: Annotated[str | None, Role.IDENTITY] = None
    parent_action_id: Annotated[str | None, Role.IDENTITY] = None


class _TrajectoryParentStepMixin(WireModel):
    parent_step_id: WireInt | None = None


class _TrajectoryExcludedMixin(WireModel):
    parent_steps_excluded: bool | None = None


class _TrajectoryAncestryMixin(WireModel):
    # Kept nullable so `[]` (known root trajectory) stays distinct from `None` (absent/unknown).
    ancestor_trajectory_ids: Annotated[list[str] | None, Role.IDENTITY] = None
    child_trajectory_ids: Annotated[list[str], Role.IDENTITY] = Field(default_factory=list)
    trajectory_depth: WireInt | None = None


class _TrajectoryMetaHeadMixin(WireModel):
    version: Annotated[str | None, Role.METADATA] = None
    title: Annotated[str | None, Role.CONTENT] = None
    principal: Principal | None = None
    status: Annotated[TrajectoryStatus | None, Role.METADATA] = None
    error: ErrorInfo | None = None


class _TrajectoryTimesMixin(WireModel):
    start_time: Annotated[Timestamp | None, Role.METADATA] = None
    end_time: Annotated[Timestamp | None, Role.METADATA] = None


class _TrajectoryAgentRequiredMixin(WireModel):
    agent: AgentMetadata


class _TrajectoryAgentPatchMixin(WireModel):
    agent: AgentMetadataPatch | None = None


class _TrajectoryEnvsMixin(WireModel):
    environments: list[EnvironmentDefinition] = Field(default_factory=list)


class _TrajectoryStepCountsMixin(WireModel):
    step_count: WireInt | None = None
    first_step_id: WireInt | None = None


class _TrajectoryTailMixin(WireModel):
    final_metrics: FinalMetrics | None = None
    tags: Annotated[list[str], Role.METADATA] = Field(default_factory=list)
    notes: Annotated[str | None, Role.CONTENT] = None
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class TrajectoryPatch(
    _TrajectoryTailMixin,
    _TrajectoryEnvsMixin,
    _TrajectoryAgentPatchMixin,
    _TrajectoryMetaHeadMixin,
    _TrajectoryExcludedMixin,
    _TrajectoryLineageHeadMixin,
):
    """Streaming trajectory metadata patch inside an ``EventRecord``."""


class ManifestTrajectory(
    _TrajectoryTailMixin,
    _TrajectoryStepCountsMixin,
    _TrajectoryEnvsMixin,
    _TrajectoryAgentPatchMixin,
    _TrajectoryTimesMixin,
    _TrajectoryMetaHeadMixin,
    _TrajectoryAncestryMixin,
    _TrajectoryExcludedMixin,
    _TrajectoryParentStepMixin,
    _TrajectoryLineageHeadMixin,
):
    """Lightweight trajectory preview inside ``meta.manifest`` (all inner fields optional)."""


class Trajectory(
    _TrajectoryTailMixin,
    _TrajectoryStepCountsMixin,
    _TrajectoryEnvsMixin,
    _TrajectoryAgentRequiredMixin,
    _TrajectoryTimesMixin,
    _TrajectoryMetaHeadMixin,
    _TrajectoryAncestryMixin,
    _TrajectoryExcludedMixin,
    _TrajectoryParentStepMixin,
    _TrajectoryLineageHeadMixin,
):
    """Full consolidated trajectory payload (``agent`` required on body records)."""

    @model_validator(mode="before")
    @classmethod
    def _reject_v1_shape(cls, value: Any) -> Any:
        if isinstance(value, dict):
            schema_version = value.get("schema_version")
            if (
                isinstance(schema_version, str) and schema_version.startswith("ATIF-v1")
            ) or "steps" in value:
                raise ValueError(
                    "Input looks like an ATIF v1.x Trajectory document "
                    "(found 'schema_version' starting with 'ATIF-v1' or a 'steps' key). "
                    "Use atif.v1.Trajectory for v1.x documents or atif.load() for "
                    "automatic format detection."
                )
        return value


class _ActionHeadMixin(WireModel):
    action_id: Annotated[str, Role.IDENTITY]
    event_ids: Annotated[list[str], Role.IDENTITY] = Field(default_factory=list)
    type: Annotated[ActionType | None, Role.METADATA] = None
    parent_action_id: Annotated[str | None, Role.IDENTITY] = None
    executor: Annotated[ActionExecutor | None, Role.METADATA] = None
    environment_name: Annotated[str | None, Role.METADATA] = None
    task_id: Annotated[str | None, Role.IDENTITY] = None
    task_detached: bool | None = None
    errored: bool | None = None
    error: ErrorInfo | None = None


class _ActionNameRequired(WireModel):
    name: Annotated[str, Role.METADATA]


class _ActionNameOptional(WireModel):
    name: Annotated[str | None, Role.METADATA] = None


class _ActionMidMixin(WireModel):
    uri: Annotated[ArdUrn | None, Role.CONTENT] = None
    arguments: JsonObject | None = None
    approval: ApprovalInfo | None = None


class _ActionOutputConsolidated(WireModel):
    output: list[ContentPart] = Field(default_factory=list)


class _ActionOutputEvent(WireModel):
    output: list[ContentPartEvent] = Field(default_factory=list)


class _ActionTailMixin(WireModel):
    canonical: CanonicalAction | None = None
    model: ModelMetadata | None = None
    metrics: StepMetrics | None = None
    start_time: Annotated[Timestamp | None, Role.METADATA] = None
    end_time: Annotated[Timestamp | None, Role.METADATA] = None
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class Action(
    _ActionTailMixin,
    _ActionOutputConsolidated,
    _ActionMidMixin,
    _ActionNameRequired,
    _ActionHeadMixin,
):
    """Consolidated action inside a :class:`Step` (``name`` required)."""

    @property
    def output_text(self) -> str:
        """Concatenate text from ``type == 'text'`` parts in :attr:`output`."""
        return "".join(
            part.text for part in self.output if part.type == "text" and part.text is not None
        )


class ActionEvent(
    _ActionTailMixin,
    _ActionOutputEvent,
    _ActionMidMixin,
    _ActionNameOptional,
    _ActionHeadMixin,
):
    """Streaming action declaration or output/enrichment update inside an ``EventRecord``."""

    @property
    def output_text(self) -> str:
        """Concatenate text from text parts in :attr:`output`."""
        return "".join(
            part.text
            for part in self.output
            if part.text is not None and (part.type is None or part.type == "text")
        )


class _StepIdRequired(WireModel):
    step_id: WireInt


class _StepIdOptional(WireModel):
    step_id: WireInt | None = None


class _StepHeadMixin(WireModel):
    event_ids: Annotated[list[str], Role.IDENTITY] = Field(default_factory=list)
    original_trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    original_trajectory_reason: Annotated[TrajectoryLineageReason | None, Role.METADATA] = None
    source: Annotated[StepSource, Role.METADATA]
    agent_name: Annotated[str | None, Role.METADATA] = None
    start_time: Annotated[Timestamp | None, Role.METADATA] = None
    end_time: Annotated[Timestamp | None, Role.METADATA] = None
    model: ModelMetadata | None = None
    compaction: CompactionInfo | None = None


class _StepBodyConsolidated(WireModel):
    content: list[ContentPart] = Field(default_factory=list)
    actions: list[Action] = Field(default_factory=list)


class _StepBodyEvent(WireModel):
    content: list[ContentPartEvent] = Field(default_factory=list)
    actions: list[ActionEvent] = Field(default_factory=list)


class _StepTailMixin(WireModel):
    citations: list[Citation] = Field(default_factory=list)
    error: ErrorInfo | None = None
    stop_reason: Annotated[StopReason | None, Role.METADATA] = None
    metrics: StepMetrics | None = None
    modified_fields: ModifiedFieldsMap | None = None
    extensions: Extensions | None = None


class Step(_StepTailMixin, _StepBodyConsolidated, _StepHeadMixin, _StepIdRequired):
    """Consolidated logical turn inside a ``StepRecord`` (``step_id`` and ``source`` required)."""

    @property
    def message_text(self) -> str:
        """Concatenate text from ``type == 'text'`` parts in :attr:`content`."""
        return "".join(
            part.text for part in self.content if part.type == "text" and part.text is not None
        )


class StepEvent(_StepTailMixin, _StepBodyEvent, _StepHeadMixin, _StepIdOptional):
    """Streaming step slice inside an ``EventRecord`` (``step_id`` optional)."""

    @property
    def message_text(self) -> str:
        """Concatenate text from text parts in :attr:`content`."""
        return "".join(
            part.text
            for part in self.content
            if part.text is not None and (part.type is None or part.type == "text")
        )


class TrajectoryEvent(WireModel):
    """Event payload wrapped by an :class:`~atif.v2.records.EventRecord`."""

    event_id: Annotated[str, Role.IDENTITY]
    branch: EventBranch | None = None
    seq: WireInt | None = None
    timestamp: Annotated[Timestamp, Role.METADATA]
    response_id: Annotated[str | None, Role.IDENTITY] = None
    session: SessionPatch | None = None
    trajectory: TrajectoryPatch | None = None
    step: StepEvent | None = None
    action: ActionEvent | None = None
    extensions: Extensions | None = None


def _rebuild_manifest_models(
    *,
    session_record_cls: type[SessionRecord],
    manifest_trajectory_record_cls: type[ManifestTrajectoryRecord],
) -> None:
    """Resolve ``DocumentManifest`` forward references once ``records.py`` defines record types."""
    ns = {
        "SessionRecord": session_record_cls,
        "ManifestTrajectoryRecord": manifest_trajectory_record_cls,
    }
    DocumentManifest.model_rebuild(_types_namespace=ns)
    DocumentMeta.model_rebuild(_types_namespace=ns)


_rebuild_canonical_models(
    final_metrics_cls=FinalMetrics,
    model_metadata_cls=ModelMetadata,
)
Action.model_rebuild()
ActionEvent.model_rebuild()
Step.model_rebuild()
StepEvent.model_rebuild()
TrajectoryEvent.model_rebuild()

__all__ = [
    "Action",
    "ActionEvent",
    "AgentMetadata",
    "AgentMetadataPatch",
    "ApprovalInfo",
    "BlobReference",
    "Citation",
    "CompactionInfo",
    "ContentPart",
    "ContentPartEvent",
    "DocumentManifest",
    "DocumentMeta",
    "EnvironmentDefinition",
    "ErrorInfo",
    "EventBranch",
    "ExtensionPayload",
    "FieldModification",
    "FinalMetrics",
    "GranularTokenUsage",
    "ManifestTrajectory",
    "McpServerDefinition",
    "MediaSource",
    "ModelMetadata",
    "ModifiedFieldsMap",
    "OutputContentPart",
    "OutputContentPartEvent",
    "Principal",
    "ReasoningContent",
    "RedactionInfo",
    "SandboxConfig",
    "SandboxMetadata",
    "Session",
    "SessionPatch",
    "SkillDefinition",
    "Step",
    "StepEvent",
    "StepMetrics",
    "SubagentDefinition",
    "ToolDefinition",
    "Trajectory",
    "TrajectoryEvent",
    "TrajectoryPatch",
    "TruncationInfo",
    "VcsInfo",
    "VcsMetadata",
]

"""ATIF v2.0 canonical action overlay models covering all 28 ``CanonicalActionType`` variants.

Variant classes keep all fields optional with ``None`` defaults so partial ``R2`` updates
in streaming ``events`` documents (e.g. ``{"shell_command": {"exit_code": 0}}``) parse
cleanly. Strict required-field completeness is enforced by the rule engine in ``validation.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field

from atif.v2.primitives import (
    ArdUrn,
    Extensions,
    FileScope,
    FileWriteOperation,
    JsonObject,
    Modality,
    Role,
    Sha256Urn,
    SyntheticContextSource,
    Timestamp,
    WireInt,
    WireModel,
)

if TYPE_CHECKING:
    from atif.v2.models import FinalMetrics, ModelMetadata

CanonicalActionType = (
    Literal[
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
        "mcp_tool",
        "extension",
        "resource_discovery",
    ]
    | str
)


class CanonicalMcpProvenance(WireModel):
    """Orthogonal MCP server and tool provenance attached to :class:`CanonicalAction`."""

    server_name: Annotated[str, Role.METADATA]
    server_identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    tool_name: Annotated[str, Role.METADATA]


class MessageParticipant(WireModel):
    """Participant in ``message_send`` / ``message_read`` canonical actions."""

    name: Annotated[str | None, Role.METADATA] = None
    trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None


class CanonicalMultiAction(WireModel):
    """Composite container bundling multiple nested :class:`CanonicalAction` items."""

    # Kept nullable so explicit `{"actions": []}` vs omitted stays unambiguous even without context.
    actions: list[CanonicalAction] | None = None


class CanonicalSubagent(WireModel):
    """Delegated subagent invocation overlay."""

    trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    uri: Annotated[str | None, Role.CONTENT] = None
    agent_name: Annotated[str | None, Role.METADATA] = None
    agent_identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    prompt: Annotated[str | None, Role.CONTENT] = None
    usage: FinalMetrics | None = None


class CanonicalMessageSend(WireModel):
    """Inter-agent or channel message send overlay."""

    sender: MessageParticipant | None = None
    recipients: list[MessageParticipant] = Field(default_factory=list)
    broadcast: bool | None = None
    task_id: Annotated[str | None, Role.IDENTITY] = None
    channel_id: Annotated[str | None, Role.IDENTITY] = None
    thread_id: Annotated[str | None, Role.IDENTITY] = None
    message_id: Annotated[str | None, Role.IDENTITY] = None
    message: Annotated[str | None, Role.CONTENT] = None


class CanonicalMessageRead(WireModel):
    """Inter-agent or channel message read overlay."""

    channel_id: Annotated[str | None, Role.IDENTITY] = None
    thread_id: Annotated[str | None, Role.IDENTITY] = None
    message_ids: Annotated[list[str], Role.IDENTITY] = Field(default_factory=list)
    senders: list[MessageParticipant] = Field(default_factory=list)
    wait: bool | None = None


class CanonicalElicitation(WireModel):
    """Structured user question or elicitation prompt overlay."""

    question: Annotated[str | None, Role.CONTENT] = None
    choices: Annotated[list[str], Role.CONTENT] = Field(default_factory=list)
    requested_schema: JsonObject | None = None


class CanonicalTimer(WireModel):
    """One-shot delay, cron schedule, or expiration timer overlay."""

    duration_sec: float | None = None
    cron_expression: Annotated[str | None, Role.METADATA] = None
    expire_time: Annotated[Timestamp | None, Role.METADATA] = None
    prompt: Annotated[str | None, Role.CONTENT] = None


class CanonicalSyntheticContext(WireModel):
    """Synthetic context injection overlay."""

    source: Annotated[SyntheticContextSource | None, Role.METADATA] = None


class CanonicalTaskStatus(WireModel):
    """Background task status poll or wait overlay."""

    task_id: Annotated[str | None, Role.IDENTITY] = None
    wait: bool | None = None
    wait_timeout_sec: float | None = None


class CanonicalTaskList(WireModel):
    """Background task listing overlay."""

    task_type: Annotated[str | None, Role.METADATA] = None
    include_completed: bool | None = None


class CanonicalTaskStop(WireModel):
    """Background task cancellation or signal overlay."""

    task_id: Annotated[str | None, Role.IDENTITY] = None
    signal: Annotated[str | None, Role.METADATA] = None
    reason: Annotated[str | None, Role.CONTENT] = None


class CanonicalShellCommand(WireModel):
    """Shell command invocation and exit-status overlay."""

    task_id: Annotated[str | None, Role.IDENTITY] = None
    cwd: Annotated[str | None, Role.CONTENT] = None
    command: Annotated[str | None, Role.CONTENT] = None
    exit_code: WireInt | None = None
    timeout_sec: float | None = None


class CanonicalShellSendInput(WireModel):
    """Interactive stdin write to a running shell task."""

    task_id: Annotated[str | None, Role.IDENTITY] = None
    input: Annotated[str | None, Role.CONTENT] = None


class CanonicalScriptExec(WireModel):
    """Script or interpreter execution overlay."""

    pid: Annotated[str | None, Role.IDENTITY] = None
    language: Annotated[str | None, Role.METADATA] = None
    path: Annotated[str | None, Role.CONTENT] = None
    source: Annotated[str | None, Role.CONTENT] = None
    arguments: Annotated[list[str], Role.CONTENT] = Field(default_factory=list)
    exit_code: WireInt | None = None


class CanonicalFileRead(WireModel):
    """File read overlay."""

    scope: Annotated[FileScope | None, Role.METADATA] = None
    path: Annotated[str | None, Role.CONTENT] = None
    line_start: WireInt | None = None
    line_end: WireInt | None = None
    digest: Annotated[Sha256Urn | None, Role.IDENTITY] = None


class CanonicalFileWrite(WireModel):
    """File create, edit, or append overlay."""

    scope: Annotated[FileScope | None, Role.METADATA] = None
    path: Annotated[str | None, Role.CONTENT] = None
    operation: Annotated[FileWriteOperation | None, Role.METADATA] = None
    diff: Annotated[str | None, Role.CONTENT] = None
    lines_added: WireInt | None = None
    lines_deleted: WireInt | None = None
    before_digest: Annotated[Sha256Urn | None, Role.IDENTITY] = None
    after_digest: Annotated[Sha256Urn | None, Role.IDENTITY] = None


class CanonicalFileSearch(WireModel):
    """Filesystem content or pattern search overlay."""

    scope: Annotated[FileScope | None, Role.METADATA] = None
    query: Annotated[str | None, Role.CONTENT] = None
    directory: Annotated[str | None, Role.CONTENT] = None
    file_extensions: Annotated[list[str], Role.METADATA] = Field(default_factory=list)


class CanonicalFileList(WireModel):
    """Directory listing or glob overlay."""

    scope: Annotated[FileScope | None, Role.METADATA] = None
    directory: Annotated[str | None, Role.CONTENT] = None
    glob_pattern: Annotated[str | None, Role.CONTENT] = None
    recurse: bool | None = None


class CanonicalFileMove(WireModel):
    """File move or rename overlay."""

    scope: Annotated[FileScope | None, Role.METADATA] = None
    source: Annotated[str | None, Role.CONTENT] = None
    destination: Annotated[str | None, Role.CONTENT] = None


class CanonicalFileDelete(WireModel):
    """File or directory deletion overlay."""

    scope: Annotated[FileScope | None, Role.METADATA] = None
    path: Annotated[str | None, Role.CONTENT] = None
    recurse: bool | None = None
    before_digest: Annotated[Sha256Urn | None, Role.IDENTITY] = None


class CanonicalSearch(WireModel):
    """Web, code, or knowledge-base search overlay."""

    query: Annotated[str | None, Role.CONTENT] = None
    source: Annotated[str | None, Role.CONTENT] = None


class CanonicalWebFetch(WireModel):
    """HTTP or web fetch overlay."""

    method: Annotated[str | None, Role.METADATA] = None
    url: Annotated[str | None, Role.CONTENT] = None
    headers: JsonObject | None = None
    request_body: Annotated[str | None, Role.CONTENT] = None
    response_status: WireInt | None = None


class CanonicalSkillActivate(WireModel):
    """Skill activation overlay."""

    skill_name: Annotated[str | None, Role.METADATA] = None
    skill_identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    prompt: Annotated[str | None, Role.CONTENT] = None


class CanonicalSkillReference(WireModel):
    """Skill reference document read overlay."""

    skill_name: Annotated[str | None, Role.METADATA] = None
    skill_identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    path: Annotated[str | None, Role.CONTENT] = None


class CanonicalSkillScript(WireModel):
    """Skill helper script invocation overlay."""

    skill_name: Annotated[str | None, Role.METADATA] = None
    skill_identifier: Annotated[ArdUrn | None, Role.IDENTITY] = None
    script_name: Annotated[str | None, Role.METADATA] = None
    arguments: Annotated[list[str], Role.CONTENT] = Field(default_factory=list)
    cwd: Annotated[str | None, Role.CONTENT] = None


class CanonicalGenerateMedia(WireModel):
    """Media generation invocation overlay."""

    modality: Annotated[Modality | None, Role.METADATA] = None
    prompt: Annotated[str | None, Role.CONTENT] = None
    model: ModelMetadata | None = None
    candidate_count: WireInt | None = None


class CanonicalExtension(WireModel):
    """Domain-specific custom canonical action extension overlay."""

    namespace: Annotated[str | None, Role.IDENTITY] = None
    data: JsonObject | None = None


class CanonicalResourceDiscovery(WireModel):
    """Dynamic tool, skill, or resource discovery overlay."""

    query: Annotated[str | None, Role.CONTENT] = None
    types: Annotated[list[str], Role.METADATA] = Field(default_factory=list)


class CanonicalAction(WireModel):
    """Harness-agnostic semantic overlay attached to ``Action.canonical``."""

    type: Annotated[CanonicalActionType | None, Role.IDENTITY] = None
    reason: Annotated[str | None, Role.CONTENT] = None
    mcp: CanonicalMcpProvenance | None = None
    multi: CanonicalMultiAction | None = None
    subagent: CanonicalSubagent | None = None
    message_send: CanonicalMessageSend | None = None
    message_read: CanonicalMessageRead | None = None
    elicitation: CanonicalElicitation | None = None
    timer: CanonicalTimer | None = None
    synthetic_context: CanonicalSyntheticContext | None = None
    task_status: CanonicalTaskStatus | None = None
    task_list: CanonicalTaskList | None = None
    task_stop: CanonicalTaskStop | None = None
    shell_command: CanonicalShellCommand | None = None
    shell_send_input: CanonicalShellSendInput | None = None
    script_exec: CanonicalScriptExec | None = None
    file_read: CanonicalFileRead | None = None
    file_write: CanonicalFileWrite | None = None
    file_search: CanonicalFileSearch | None = None
    file_list: CanonicalFileList | None = None
    file_move: CanonicalFileMove | None = None
    file_delete: CanonicalFileDelete | None = None
    search: CanonicalSearch | None = None
    web_fetch: CanonicalWebFetch | None = None
    skill_activate: CanonicalSkillActivate | None = None
    skill_reference: CanonicalSkillReference | None = None
    skill_script: CanonicalSkillScript | None = None
    generate_media: CanonicalGenerateMedia | None = None
    extension: CanonicalExtension | None = None
    resource_discovery: CanonicalResourceDiscovery | None = None
    extensions: Extensions | None = None


def _rebuild_canonical_models(
    *,
    final_metrics_cls: type[FinalMetrics],
    model_metadata_cls: type[ModelMetadata],
) -> None:
    """Resolve forward references once ``models.py`` finishes defining shared metadata classes."""
    ns = {
        "CanonicalAction": CanonicalAction,
        "FinalMetrics": final_metrics_cls,
        "ModelMetadata": model_metadata_cls,
    }
    CanonicalSubagent.model_rebuild(_types_namespace=ns)
    CanonicalGenerateMedia.model_rebuild(_types_namespace=ns)
    CanonicalMultiAction.model_rebuild(_types_namespace=ns)
    CanonicalAction.model_rebuild(_types_namespace=ns)


__all__ = [
    "CanonicalAction",
    "CanonicalActionType",
    "CanonicalElicitation",
    "CanonicalExtension",
    "CanonicalFileDelete",
    "CanonicalFileList",
    "CanonicalFileMove",
    "CanonicalFileRead",
    "CanonicalFileSearch",
    "CanonicalFileWrite",
    "CanonicalGenerateMedia",
    "CanonicalMcpProvenance",
    "CanonicalMessageRead",
    "CanonicalMessageSend",
    "CanonicalMultiAction",
    "CanonicalResourceDiscovery",
    "CanonicalScriptExec",
    "CanonicalSearch",
    "CanonicalShellCommand",
    "CanonicalShellSendInput",
    "CanonicalSkillActivate",
    "CanonicalSkillReference",
    "CanonicalSkillScript",
    "CanonicalSubagent",
    "CanonicalSyntheticContext",
    "CanonicalTaskList",
    "CanonicalTaskStatus",
    "CanonicalTaskStop",
    "CanonicalTimer",
    "CanonicalWebFetch",
    "FileScope",
    "MessageParticipant",
]

"""Record types of a Gemini CLI session file.

https://github.com/google-gemini/gemini-cli/blob/v0.74.0/packages/core/src/services/chatRecordingTypes.ts
"""

from typing import Any, Literal, NotRequired, TypedDict

# ---- Types that chatRecordingTypes.ts imports ----


class Part(TypedDict):
    mediaResolution: NotRequired[dict[str, object]]
    codeExecutionResult: NotRequired[dict[str, object]]
    executableCode: NotRequired[dict[str, object]]
    fileData: NotRequired[dict[str, object]]
    functionCall: NotRequired[dict[str, object]]
    functionResponse: NotRequired[dict[str, object]]
    inlineData: NotRequired[dict[str, object]]
    text: NotRequired[str]
    thought: NotRequired[bool]
    thoughtSignature: NotRequired[str]
    videoMetadata: NotRequired[dict[str, object]]


type PartUnion = Part | str
type PartListUnion = list[PartUnion] | PartUnion

type Status = Literal[
    "validating",
    "scheduled",
    "error",
    "success",
    "executing",
    "cancelled",
    "awaiting_approval",
]

type ToolResultDisplay = str | list[object] | dict[str, object]


class ThoughtSummary(TypedDict):
    subject: str
    description: str


# ---- chatRecordingTypes.ts ----


class TokensSummary(TypedDict):
    input: int
    output: int
    cached: int
    thoughts: NotRequired[int]
    tool: NotRequired[int]
    total: int


type MemoryValidationStatus = Literal["passed", "failed", "unknown"]


class MemoryScratchpad(TypedDict):
    version: Literal[1]
    workflowSummary: NotRequired[str]
    toolSequence: NotRequired[list[str]]
    touchedPaths: NotRequired[list[str]]
    validationStatus: NotRequired[MemoryValidationStatus]


class BaseMessageRecord(TypedDict):
    id: str
    timestamp: str
    content: PartListUnion
    displayContent: NotRequired[PartListUnion]


class ToolCallRecord(TypedDict):
    id: str
    name: str
    args: dict[str, object]
    result: NotRequired[PartListUnion | None]
    status: Status
    timestamp: str
    agentId: NotRequired[str]
    displayName: NotRequired[str]
    description: NotRequired[str]
    resultDisplay: NotRequired[ToolResultDisplay]
    renderOutputAsMarkdown: NotRequired[bool]


class TimedThoughtSummary(ThoughtSummary):
    timestamp: str


# Python has no "&", so each half of ConversationRecordExtra is written into its own class.
type MessageRecord = (
    UserMessageRecord
    | InfoMessageRecord
    | ErrorMessageRecord
    | WarningMessageRecord
    | GeminiMessageRecord
)


class UserMessageRecord(BaseMessageRecord):
    type: Literal["user"]


class InfoMessageRecord(BaseMessageRecord):
    type: Literal["info"]


class ErrorMessageRecord(BaseMessageRecord):
    type: Literal["error"]


class WarningMessageRecord(BaseMessageRecord):
    type: Literal["warning"]


class GeminiMessageRecord(BaseMessageRecord):
    type: Literal["gemini"]
    toolCalls: NotRequired[list[ToolCallRecord]]
    thoughts: NotRequired[list[TimedThoughtSummary]]
    tokens: NotRequired[TokensSummary | None]
    model: NotRequired[str]


class ConversationRecord(TypedDict):
    sessionId: str
    projectHash: str
    startTime: str
    lastUpdated: str
    messages: list[MessageRecord]
    summary: NotRequired[str]
    memoryScratchpad: NotRequired[MemoryScratchpad]
    directories: NotRequired[list[str]]
    kind: NotRequired[Literal["main", "subagent"]]


class ResumedSessionData(TypedDict):
    conversation: ConversationRecord
    filePath: str


class LoadConversationOptions(TypedDict):
    maxMessages: NotRequired[int]
    metadataOnly: NotRequired[bool]


# "$" cannot start a Python field name, so records with a "$" key use the call form.
RewindRecord = TypedDict("RewindRecord", {"$rewindTo": str})


class ToolCallPatch(TypedDict):
    id: str
    result: NotRequired[PartListUnion | None]


class MessagePatch(TypedDict):
    id: str
    content: NotRequired[PartListUnion]
    toolCalls: NotRequired[list[ToolCallPatch]]


MessagePatchRecord = TypedDict("MessagePatchRecord", {"$patch": "HistoryPatch"})


class HistoryPatch(TypedDict):
    id: NotRequired[str]
    content: NotRequired[PartListUnion]
    toolCalls: NotRequired[list[ToolCallPatch]]
    updates: NotRequired[list[MessagePatch]]
    removeIds: NotRequired[list[str]]
    orderIds: NotRequired[list[str]]


MetadataUpdateRecord = TypedDict("MetadataUpdateRecord", {"$set": "MetadataUpdate"})


class MetadataUpdate(TypedDict):
    sessionId: NotRequired[str]
    projectHash: NotRequired[str]
    startTime: NotRequired[str]
    lastUpdated: NotRequired[str]
    summary: NotRequired[str]
    memoryScratchpad: NotRequired[MemoryScratchpad]
    directories: NotRequired[list[str]]
    kind: NotRequired[Literal["main", "subagent"]]
    messages: NotRequired[list[MessageRecord]]


class PartialMetadataRecord(TypedDict):
    sessionId: str
    projectHash: str
    startTime: NotRequired[str]
    lastUpdated: NotRequired[str]
    summary: NotRequired[str]
    memoryScratchpad: NotRequired[MemoryScratchpad]
    directories: NotRequired[list[str]]
    kind: NotRequired[Literal["main", "subagent"]]


# ---- Extra Helper Functions ----


def get_texts(content: PartListUnion | None) -> list[str]:
    items = content if isinstance(content, list) else [content]
    parts = [{"text": item} if isinstance(item, str) else item for item in items if item]
    return [part["text"] for part in parts if part.get("text") and not part.get("thought")]


def get_tool_responses(content: PartListUnion | None) -> list[dict[str, Any]]:
    parts = content if isinstance(content, list) else [content]
    return [
        part["functionResponse"]
        for part in parts
        if isinstance(part, dict) and "functionResponse" in part
    ]


def is_state_snapshot(record: MessageRecord) -> bool:
    """Check if the message is the state snapshot of a compression.

    Only the first text counts. When Gemini shortens tool outputs, it logs the old snapshot again,
    joined with `<session_context>` into one message (0.54 to 0.68), which is not a new snapshot.
    """
    first_texts = get_texts(record["content"])[:1]
    return any("<state_snapshot>" in text for text in first_texts)


def get_media(content: PartListUnion | None) -> list[dict[str, object]]:
    """Get the media in a user message or tool result: images, PDFs, audio and video.

    Depending on the version, model and media type, Gemini puts a media into its own part, into
    `functionResponse.parts`, or under `__binary_injection__`.
    """
    parts = [*content] if isinstance(content, list) else [content]
    for tool_response in get_tool_responses(content):
        parts += tool_response.get("parts", [])
        parts += tool_response["response"].get("__binary_injection__", [])
    return [part["inlineData"] for part in parts if isinstance(part, dict) and "inlineData" in part]

"""Step and action builders for the Gemini CLI translator."""

import json
from typing import Any

from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.normalize import normalize_token_metrics
from atif.adapters.gemini_cli.conversation import Message
from atif.adapters.gemini_cli.records import (
    ErrorMessageRecord,
    GeminiMessageRecord,
    MessageRecord,
    ThoughtSummary,
    TokensSummary,
    ToolCallRecord,
    UserMessageRecord,
    get_media,
    get_texts,
    get_tool_responses,
    is_state_snapshot,
)

SYSTEM_TEXTS = (
    # core/src/core/client.ts
    "Here is the user's editor context",
    "Here is a summary of changes in the user's editor context",
    "System: Potential loop detected.",
    "System: Please continue.",  # until 0.41
    # core/src/utils/environmentContext.ts
    "<session_context>",
    "- **Workspace Directories:**",
    # core/src/utils/approvalModeUtils.ts
    "User has manually exited Plan Mode.",
    # core/src/utils/historyHardening.ts
    "[The previous response was interrupted before it completed.]",
    # cli/src/ui/hooks/useGeminiStream.ts
    "[System: You successfully executed a tool but returned an empty response.",
    # core/src/utils/fastAckHelper.ts (subagents)
    "Background execution update:",
    # core/src/agents/local-executor.ts (subagents)
    "You have exceeded the time limit.",
    "You have exceeded the maximum number of turns.",
    "You have stopped calling tools without finishing.",
)


def _is_system_text(record: MessageRecord) -> bool:
    text = "".join(get_texts(record["content"])[:1])
    # NOTE: In headless mode, Gemini joins a hook's text and the user's prompt into one text. That
    # one is still the user's message, so a hook's text only counts if nothing follows it.
    if text.startswith("<hook_context>"):
        return text.endswith("</hook_context>")
    return text.startswith(SYSTEM_TEXTS)


def _to_system_step(record: MessageRecord) -> dict[str, Any]:
    return {
        "source": "system",
        "content": [{"text": text} for text in get_texts(record["content"])],
    }


def _to_compaction_step(record: MessageRecord) -> dict[str, Any]:
    summary = "\n".join(get_texts(record["content"]))
    return {
        "source": "system",
        "content": [{"text": summary}],
        "compaction": {"boundary": "replace", "summary": summary},
    }


def _to_canonical(call: ToolCallRecord) -> dict[str, Any] | None:
    canonical = canonicalize_action(call["name"], call["args"])
    # NOTE: A subagent has its own trajectory.
    if canonical and "agentId" in call:
        canonical["subagent"]["trajectory_id"] = call["agentId"]
    return canonical


def _to_action(call: ToolCallRecord) -> dict[str, Any]:
    action = {
        "action_id": call["id"],
        "type": "tool",
        "name": call["name"],
        "arguments": call["args"],
    }
    if canonical := _to_canonical(call):
        action["canonical"] = canonical
    return action


def _to_thought_text(thought: ThoughtSummary) -> str:
    # NOTE: Both fields are required, but either one can be empty.
    title, text = thought["subject"], thought["description"]
    if title and text:
        return f"{title}: {text}"
    return title or text


def _to_agent_step(record: GeminiMessageRecord) -> dict[str, Any]:
    thoughts = [_to_thought_text(thought) for thought in record.get("thoughts", [])]
    texts = get_texts(record["content"])
    calls = record.get("toolCalls", [])
    tokens = record.get("tokens")
    # NOTE: Until v0.68, Gemini logs a call only after it has finished. If the run is cut off before
    # that, the call is missing, but its output tokens are still counted.
    is_call_missing = not calls and not texts and tokens is not None and tokens["output"] > 0
    step = {
        "source": "agent",
        "content": [
            *({"reasoning": {"text": thought, "summarized": True}} for thought in thoughts),
            *({"text": text} for text in texts),
            *({"action_id": call["id"]} for call in calls),
        ],
        "actions": [_to_action(call) for call in calls],
        "stop_reason": "tools" if calls or is_call_missing else "completed",
    }
    if "model" in record:
        step["model"] = {"name": record["model"]}
    if tokens:
        step["metrics"] = _to_metrics(tokens)
    if not step["content"]:
        # NOTE: Gemini can answer a tool result with nothing but token counts.
        # https://github.com/google-gemini/gemini-cli/blob/v0.74.0/packages/core/src/core/geminiChat.ts#L1900-L1912
        # ATIF SPEC rule R9 would mistake that for an update to the previous step and overwrite its
        # tokens. To avoid that, we intentionally add `start_time`, so that R9 doesn't match and
        # the tokens are tracked in their own step.
        step["start_time"] = record["timestamp"]
    return step


def _to_metrics(tokens: TokensSummary) -> dict[str, int]:
    thoughts = tokens.get("thoughts", 0)
    return normalize_token_metrics(
        input_tokens=tokens["input"] + tokens.get("tool", 0),
        output_tokens=tokens["output"] + thoughts,
        cache_read=tokens["cached"],
        reasoning=thoughts,
    )


def _to_user_step(record: UserMessageRecord) -> dict[str, Any]:
    """Build the step of a user message, with its texts and attached media in their logged order."""
    parts = record["content"] if isinstance(record["content"], list) else [record["content"]]
    # NOTE Gemini also logs tool results as user messages, which we intentionally skip here.
    is_tool_result = bool(get_tool_responses(parts))
    content = []
    for part in parts:
        content += [{"text": text} for text in get_texts(part)]
        if not is_tool_result:
            content += [_to_media(item) for item in get_media(part)]
    return {"source": "user", "content": content}


def _to_error_step(record: ErrorMessageRecord) -> dict[str, Any]:
    text = "\n".join(get_texts(record["content"]))
    return {
        "source": "system",
        "content": [{"text": text}],
        "error": {"message": text},
        "stop_reason": "errored",
    }


def _to_media(media: dict[str, Any]) -> dict[str, Any]:
    uri = f"data:{media['mimeType']};base64,{media['data']}"
    return {"source": {"media_type": media["mimeType"], "uri": uri}}


def _to_tool_output(call: ToolCallRecord) -> dict[str, Any]:
    texts, errors = [], []
    for tool_response in get_tool_responses(call.get("result")):
        response = tool_response["response"]
        text = response.get("output", response.get("error", json.dumps(response)))
        texts.append(text)
        errors.append(response.get("error", text))
    media = [_to_media(item) for item in get_media(call.get("result"))]

    output = {
        "action_id": call["id"],
        "output": [{"text": text} for text in texts] + media,
        "errored": call["status"] != "success",
        "end_time": call["timestamp"],
    }
    if output["errored"]:
        output["error"] = {"message": "\n".join(errors)}
    return output


def to_step(message: Message) -> dict[str, Any] | None:
    record = message.record
    if message.skip:
        return None
    if _is_system_text(record):
        step = _to_system_step(record)
    elif record["type"] == "user":
        step = _to_compaction_step(record) if is_state_snapshot(record) else _to_user_step(record)
    elif record["type"] == "gemini":
        step = _to_agent_step(record)
    elif record["type"] == "error":
        step = _to_error_step(record)
    else:
        # NOTE: `info` and `warning` are ignored on purpose.
        return None
    return step if step["content"] or "metrics" in step else None


def to_tool_outputs(message: Message) -> list[dict[str, Any]]:
    calls = message.record.get("toolCalls", [])
    return [_to_tool_output(call) for call in calls if call.get("result")]

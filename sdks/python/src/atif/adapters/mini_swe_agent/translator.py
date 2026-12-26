# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""mini-swe-agent ``*.traj.json`` -> ATIF v2.0 EventStream & Bundle translator.

mini-swe-agent saves one JSON document per run: ``info`` (config, version, exit status),
``messages`` and ``trajectory_format``. ``messages`` has one of three shapes, set by the
model class that made the run:

* tool calls (``litellm``): assistant messages carry ``tool_calls`` and each result is a
  ``role: "tool"`` message with the same ``tool_call_id``.
* text (``litellm_textbased``): the command sits in the assistant text and each result is
  a ``role: "user"`` message that carries ``extra.returncode``.
* Responses API (``litellm_response``): each model turn is the raw ``object: "response"``
  and each result is a ``type: "function_call_output"`` item with the same ``call_id``.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from atif.adapters._common import consolidate_events
from atif.adapters._common._helpers import EPOCH_ISO, safe_float, safe_optional_int
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import exit_code_canonical, parse_tool_args
from atif.errors import UnsupportedFormatError

from .parser import (
    AGENT_NAME,
    EXTENSION_NAMESPACE,
    NOT_EXECUTED_INFO,
    content_parts,
    decode_raw_text,
    derive_session_id,
    is_supported_format,
    is_trajectory_document,
    load_trajectory_document,
    map_exit_status,
    mapping,
    message_timestamp,
    non_empty_str,
    parts_text,
    reasoning_part,
    response_stop_reason,
    usage_metrics,
)

if TYPE_CHECKING:
    from atif.v2 import AtifTrajectoriesDocument, TrajectoryWithSteps

_DEFAULT_TOOL = "bash"
_ERROR_MESSAGE_LIMIT = 500
_Call = tuple[str | None, str, dict[str, Any]]


class MiniSweAgentTranslator:
    """Stateful translator from one mini-swe-agent document to ATIF v2.0 event records."""

    def __init__(
        self, document: Mapping[str, Any], *, session_id: str, trajectory_id: str = ""
    ) -> None:
        self._info = mapping(document.get("info"))
        self._config = mapping(self._info.get("config"))
        raw_messages = document.get("messages")
        self._messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
        self._trajectory_format = non_empty_str(document.get("trajectory_format"))
        self._session_id = session_id
        self._trajectory_id = trajectory_id.strip() or session_id
        self._model = non_empty_str(mapping(self._config.get("model")).get("model_name"))
        self._cwd = non_empty_str(mapping(self._config.get("environment")).get("cwd")) or ""
        self._events: list[dict[str, Any]] = []
        self._seq = 0
        self._last_ts = ""
        self._first_ts = next(
            (
                ts
                for msg in self._messages
                if isinstance(msg, Mapping) and (ts := self._native_ts(msg))
            ),
            "",
        )
        self._used_action_ids: set[str] = set()
        self._used_response_ids: set[str] = set()
        # Actions of the latest turn that wait for a result, in call order.
        self._pending: deque[str] = deque()
        self._by_native_id: dict[str, deque[str]] = {}
        self._canonical_types: dict[str, str] = {}
        self._native_of: dict[str, str] = {}
        self._message_events: dict[int, tuple[str, str]] = {}
        # Indexes of the messages that emitted an event, in ascending order.
        self._message_order: list[int] = []
        self._exit: Mapping[str, Any] | None = None

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _native_ts(message: Mapping[str, Any]) -> str:
        if ts := message_timestamp(message):
            return ts
        # A compaction message has no time of its own; the summary call inside it does.
        compaction = mapping(mapping(message.get("extra")).get("compaction"))
        return message_timestamp(mapping(compaction.get("response")))

    def _ts(self, message: Mapping[str, Any]) -> str:
        """Time of ``message``; one without a time reuses the last or first observed time."""
        if ts := self._native_ts(message):
            self._last_ts = ts
            return ts
        return self._last_ts or self._first_ts or EPOCH_ISO

    def _push(self, kind: str, ts: str, index: int | None = None, **payload: Any) -> str:
        self._seq += 1
        event_id = f"msa-{kind}-{self._seq}"
        self._events.append(
            make_atif_event(
                session_id=self._session_id,
                trajectory_id=self._trajectory_id,
                event_id=event_id,
                timestamp=ts,
                **payload,
            )
        )
        if index is not None:
            if index not in self._message_events:
                self._message_order.append(index)
            first, _ = self._message_events.get(index, (event_id, event_id))
            self._message_events[index] = (first, event_id)
        return event_id

    def _new_action_id(self, native_id: str | None, index: int, position: int) -> str:
        """Return a trajectory-unique action ID; a reused native call ID is scoped to its turn."""
        base = native_id or f"msa-call-{index}-{position}"
        action_id = base
        attempt = 0
        while action_id in self._used_action_ids:
            attempt += 1
            action_id = f"{base}#{index}-{position}" + (f"-{attempt}" if attempt > 1 else "")
        self._used_action_ids.add(action_id)
        return action_id

    def _response_id(self, raw: Any) -> str | None:
        """Return the provider response ID, or ``None`` when an earlier call already used it.

        Events that share a response ID merge into one step. Each message here is its own
        model call, so an ID that a proxy repeats must not merge two calls.
        """
        response_id = non_empty_str(raw)
        if response_id is None or response_id in self._used_response_ids:
            return None
        self._used_response_ids.add(response_id)
        return response_id

    def _resolve_result(self, native_id: str | None, index: int) -> tuple[str, bool]:
        """Return ``(action_id, is_orphan)`` for a result with an optional native call ID."""
        if native_id:
            queue = self._by_native_id.get(native_id)
            if queue:
                # A provider can reuse a call ID in a later turn. The result then belongs to
                # the latest turn's call, not to a call that an earlier turn left unanswered.
                action_id = next((c for c in queue if c in self._pending), queue[0])
                queue.remove(action_id)
                if action_id in self._pending:
                    self._pending.remove(action_id)
                return action_id, False
            return self._new_action_id(native_id, index, 1), True
        if self._pending:
            action_id = self._pending.popleft()
            queue = self._by_native_id.get(self._native_of.get(action_id, ""))
            if queue and action_id in queue:
                queue.remove(action_id)
            return action_id, False
        return self._new_action_id(f"msa-orphan-{index}", index, 1), True

    # ------------------------------------------------------------------- header

    def _emit_header(self) -> None:
        agent: dict[str, Any] = {"name": AGENT_NAME}
        if version := non_empty_str(self._info.get("mini_version")):
            agent["version"] = version
        if self._model:
            agent["model"] = {"name": self._model}
        trajectory: dict[str, Any] = {"agent": agent}
        if self._cwd:
            trajectory["environments"] = [{"cwd": self._cwd}]
        native: dict[str, Any] = {}
        if self._trajectory_format:
            native["trajectory_format"] = self._trajectory_format
        for key in ("agent_type", "model_type", "environment_type"):
            if value := non_empty_str(self._config.get(key)):
                native[key] = value
        for key in ("exit_status", "submission"):
            if value := non_empty_str(self._info.get(key)):
                native[key] = value
        # The run's own totals. They also count a call that left no message.
        stats = mapping(self._info.get("model_stats"))
        if (api_calls := safe_optional_int(stats.get("api_calls"))) is not None:
            native["api_calls"] = api_calls
        if (cost := safe_float(stats.get("instance_cost"), 0.0)) > 0.0:
            native["instance_cost"] = cost
        if native:
            trajectory["extensions"] = {EXTENSION_NAMESPACE: native}
        self._push("hdr", self._first_ts or EPOCH_ISO, trajectory=trajectory)

    # ------------------------------------------------------------------ actions

    def _build_actions(
        self, calls: list[_Call], index: int, ts: str, *, rejected: str | None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Build ``(actions, action content markers)`` for the calls of one model turn."""
        actions: list[dict[str, Any]] = []
        markers: list[dict[str, Any]] = []
        # A result without a call ID belongs to the latest turn. A call that an earlier
        # turn left without a result (a rejected or submitted command) never takes it.
        self._pending.clear()
        for position, (native_id, name, arguments) in enumerate(calls, start=1):
            action_id = self._new_action_id(native_id, index, position)
            action: dict[str, Any] = {
                "action_id": action_id,
                "type": "tool",
                "name": name,
                "arguments": arguments,
                "start_time": ts,
            }
            canonical = canonicalize_action(name, arguments, cwd=self._cwd)
            if canonical is not None:
                action["canonical"] = canonical
                if isinstance(canonical.get("type"), str):
                    self._canonical_types[action_id] = canonical["type"]
            if rejected is not None:
                # mini-swe-agent did not run a call from a turn that it rejected.
                action["errored"] = True
                action["error"] = {"code": "format_error", "message": rejected}
                action["end_time"] = ts
            else:
                self._pending.append(action_id)
                if native_id:
                    self._by_native_id.setdefault(native_id, deque()).append(action_id)
                    self._native_of[action_id] = native_id
            actions.append(action)
            markers.append({"type": "action", "action_id": action_id})
        return actions, markers

    @staticmethod
    def _extra_action_calls(extra: Mapping[str, Any]) -> list[_Call]:
        """Calls from ``extra.actions``, the parsed commands of a text-form or human turn."""
        calls: list[_Call] = []
        raw_actions = extra.get("actions")
        for action in raw_actions if isinstance(raw_actions, list) else []:
            if isinstance(action, Mapping) and isinstance(action.get("command"), str):
                calls.append(
                    (
                        non_empty_str(action.get("tool_call_id")),
                        _DEFAULT_TOOL,
                        {"command": action["command"]},
                    )
                )
        return calls

    @staticmethod
    def _tool_call(native_id: Any, name: Any, arguments: Any) -> _Call:
        return (
            non_empty_str(native_id),
            non_empty_str(name) or _DEFAULT_TOOL,
            parse_tool_args(arguments, non_mapping_key="command", keep_raw_str=True),
        )

    # -------------------------------------------------------------- agent turns

    def _chat_turn(self, message: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[_Call]]:
        """Content parts and calls of a Chat Completions assistant message."""
        parts: list[dict[str, Any]] = []
        blocks = message.get("thinking_blocks")
        for block in blocks if isinstance(blocks, list) else []:
            # A redacted block holds no text; its opaque ``data`` is kept as the signature.
            if isinstance(block, Mapping) and (
                part := reasoning_part(
                    block.get("thinking"), block.get("signature") or block.get("data")
                )
            ):
                parts.append(part)
        # litellm names the reasoning text ``reasoning_content``; OpenRouter names it ``reasoning``.
        has_text = any(part["reasoning"].get("text") for part in parts)
        if not has_text and (
            part := reasoning_part(message.get("reasoning_content"))
            or reasoning_part(message.get("reasoning"))
        ):
            parts.append(part)
        parts.extend(content_parts(message.get("content")))
        if refusal := non_empty_str(message.get("refusal")):
            parts.append({"text": refusal})
        calls: list[_Call] = []
        raw_calls = message.get("tool_calls")
        for call in raw_calls if isinstance(raw_calls, list) else []:
            if isinstance(call, Mapping):
                function = mapping(call.get("function"))
                calls.append(
                    self._tool_call(call.get("id"), function.get("name"), function.get("arguments"))
                )
        return parts, calls

    def _response_turn(
        self, response: Mapping[str, Any]
    ) -> tuple[list[dict[str, Any]], list[_Call]]:
        """Content parts and calls of a Responses API turn, in output order.

        Each call leaves an action marker without an ID at its place in the parts.
        """
        parts: list[dict[str, Any]] = []
        calls: list[_Call] = []
        output = response.get("output")
        for item in output if isinstance(output, list) else []:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "message":
                parts.extend(content_parts(item.get("content")))
            elif item_type == "reasoning":
                summary = parts_text(content_parts(item.get("summary")))
                text = parts_text(content_parts(item.get("content")))
                if part := reasoning_part(text or summary, item.get("encrypted_content")):
                    if summary and not text:
                        part["reasoning"]["summarized"] = True
                    parts.append(part)
            elif item_type == "function_call":
                calls.append(
                    self._tool_call(
                        item.get("call_id") or item.get("id"),
                        item.get("name"),
                        item.get("arguments"),
                    )
                )
                parts.append({"type": "action"})
        return parts, calls

    def _emit_agent_step(
        self,
        message: Mapping[str, Any],
        index: int,
        ts: str,
        *,
        rejected: str | None = None,
    ) -> None:
        """Emit one agent step for a model turn; ``rejected`` holds the format error, if any."""
        extra = mapping(message.get("extra"))
        is_response = message.get("object") == "response" or isinstance(message.get("output"), list)
        response = message if is_response else mapping(extra.get("response"))
        parts, calls = self._response_turn(message) if is_response else self._chat_turn(message)
        if not calls and rejected is None:
            calls = self._extra_action_calls(extra)
        actions, markers = self._build_actions(calls, index, ts, rejected=rejected)
        # Calls with a known place in the output keep it; the others follow the text.
        open_markers = [part for part in parts if part.get("type") == "action"]
        for marker, filled in zip(open_markers, markers, strict=False):
            marker["action_id"] = filled["action_id"]
        parts.extend(markers[len(open_markers) :])

        explicit = response_stop_reason(response)
        if explicit and explicit not in ("completed", "tools"):
            stop_reason = explicit
        elif not actions and self._refused(message):
            stop_reason = "refused"
        elif rejected is not None:
            stop_reason = "errored"
        elif actions:
            stop_reason = "tools"
        else:
            stop_reason = explicit or "completed"

        step: dict[str, Any] = {"source": "agent"}
        step_model = non_empty_str(response.get("model"))
        if step_model and not self._is_configured_model(step_model):
            step["model"] = {"name": step_model}
        if parts:
            step["content"] = parts
        if actions:
            step["actions"] = actions
        step["stop_reason"] = stop_reason
        if rejected is not None:
            step["error"] = {"code": "format_error", "message": rejected}
        if metrics := self._metrics(response.get("usage"), extra.get("cost")):
            step["metrics"] = metrics
        self._push("a", ts, index, response_id=self._response_id(response.get("id")), step=step)

    @staticmethod
    def _refused(message: Mapping[str, Any]) -> bool:
        """True when the turn carries refusal text: a chat ``refusal`` or a refusal part."""
        if non_empty_str(message.get("refusal")):
            return True
        output = message.get("output")
        for holder in (message, *(output if isinstance(output, list) else [])):
            content = holder.get("content") if isinstance(holder, Mapping) else None
            for part in content if isinstance(content, list) else []:
                if (
                    isinstance(part, Mapping)
                    and part.get("type") == "refusal"
                    and non_empty_str(part.get("refusal"))
                ):
                    return True
        return False

    def _is_configured_model(self, name: str) -> bool:
        """True when ``name`` is the configured model, with or without its provider prefix."""
        configured = self._model or ""
        return name == configured or configured.endswith(f"/{name}")

    @staticmethod
    def _metrics(usage: Any, cost: Any) -> dict[str, Any]:
        metrics = usage_metrics(usage)
        cost_usd = safe_float(cost, 0.0)
        if cost_usd > 0.0:
            metrics["cost_usd"] = cost_usd
        return metrics

    # ------------------------------------------------------------------ results

    def _emit_result(self, message: Mapping[str, Any], index: int, native_id: str | None) -> None:
        extra = mapping(message.get("extra"))
        ts = self._ts(message)
        action_id, orphan = self._resolve_result(native_id, index)
        raw_output = message.get("output") if "output" in message else message.get("content")
        parts = content_parts(raw_output) or content_parts(extra.get("raw_output"))
        exception_info = non_empty_str(extra.get("exception_info"))
        # mini-swe-agent pads each call that returned no output with a placeholder result:
        # the submit command, and the calls after it that never ran. Such a call did not
        # fail and has no real exit code.
        not_executed = exception_info == NOT_EXECUTED_INFO
        # A command that raised (a timeout, for example) carries -1, which is not an exit code.
        exit_code = None if exception_info else safe_optional_int(extra.get("returncode"))
        action: dict[str, Any] = {"action_id": action_id}
        if orphan:
            # A result without its call (a trimmed or resumed log) is kept, not dropped.
            action["type"] = "tool"
            action["name"] = _DEFAULT_TOOL
        if not not_executed:
            errored = exception_info is not None or exit_code not in (None, 0)
            action["errored"] = errored
            # An exit code is a signed 32-bit value; a larger number still marks a failure.
            in_range = exit_code if exit_code is not None and abs(exit_code) < 2**31 else None
            if canonical := exit_code_canonical(self._canonical_types.get(action_id), in_range):
                action["canonical"] = canonical
            if errored:
                text = (
                    (exception_info or "").strip()
                    or (non_empty_str(extra.get("raw_output")) or "").strip()
                    or parts_text(parts).strip()
                    or "Command failed"
                )
                action["error"] = {
                    "code": non_empty_str(extra.get("exception_type")) or "tool_error",
                    "message": text[:_ERROR_MESSAGE_LIMIT],
                }
        if parts:
            action["output"] = parts
        action["end_time"] = ts
        self._push("tr", ts, index, action=action)

    # -------------------------------------------------------- user-role messages

    def _emit_compaction(self, message: Mapping[str, Any], index: int) -> None:
        compaction = mapping(mapping(message.get("extra")).get("compaction"))
        response = mapping(compaction.get("response"))
        response_extra = mapping(response.get("extra"))
        ts = self._ts(message)
        info: dict[str, Any] = {"trigger": "limit", "boundary": "replace"}
        if summary := non_empty_str(response.get("content")):
            info["summary"] = summary.strip()
        replaced = compaction.get("replaced_messages")
        if isinstance(replaced, list) and len(replaced) == 2:
            start, end = safe_optional_int(replaced[0]), safe_optional_int(replaced[1])
            if start is not None and end is not None:
                # Only earlier messages have events here, and a corrupt range is never walked.
                first = bisect_left(self._message_order, start)
                last = bisect_left(self._message_order, end) - 1
                if first <= last:
                    info["event_id_start"] = self._message_events[self._message_order[first]][0]
                    info["event_id_end"] = self._message_events[self._message_order[last]][1]
        step: dict[str, Any] = {"source": "system", "compaction": info}
        if parts := content_parts(message.get("content")):
            step["content"] = parts
        raw_response = mapping(response_extra.get("response"))
        if metrics := self._metrics(raw_response.get("usage"), response_extra.get("cost")):
            step["metrics"] = metrics
        self._push(
            "cmp", ts, index, response_id=self._response_id(raw_response.get("id")), step=step
        )

    def _emit_format_error(self, message: Mapping[str, Any], index: int) -> None:
        """Emit the rejected model turn stored inside a format-error message, then the message.

        mini-swe-agent does not keep a turn that it could not parse as its own message. The
        billed response lives in ``extra.response`` of the error message that answers it.
        """
        extra = mapping(message.get("extra"))
        ts = self._ts(message)
        parts = content_parts(message.get("content"))
        reason = (parts_text(parts).strip() or "Format error")[:_ERROR_MESSAGE_LIMIT]
        response = extra.get("response")
        turn: dict[str, Any] | None = None
        if isinstance(response, Mapping):
            if response.get("object") == "response" or isinstance(response.get("output"), list):
                turn = {**response, "extra": {"cost": extra.get("cost")}}
            else:
                choices = response.get("choices")
                first = choices[0] if isinstance(choices, list) and choices else None
                turn = {
                    **mapping(mapping(first).get("message")),
                    "extra": {"response": response, "cost": extra.get("cost")},
                }
                # A response without a message still bills; the text form keeps the reply apart.
                if first is None and (text := non_empty_str(extra.get("model_response"))):
                    turn["content"] = text
        elif text := non_empty_str(extra.get("model_response")) or non_empty_str(response):
            # mini-swe-agent saves ``repr(response)`` when it cannot serialize the response.
            turn = {"content": text, "extra": {"cost": extra.get("cost")}}
        if turn is not None:
            self._emit_agent_step(turn, index, ts, rejected=reason)
        if parts:
            self._push("s", ts, index, step={"source": "system", "content": parts})

    def _emit_user(self, message: Mapping[str, Any], index: int) -> None:
        extra = mapping(message.get("extra"))
        if "compaction" in extra:
            self._emit_compaction(message, index)
        elif extra.get("interrupt_type") == "FormatError":
            self._emit_format_error(message, index)
        elif "returncode" in extra or "raw_output" in extra:
            # Text-form result, or the result of a command that the human typed.
            self._emit_result(message, index, None)
        else:
            ts = self._ts(message)
            step: dict[str, Any] = {"source": "user"}
            parts = content_parts(message.get("content"))
            if calls := self._extra_action_calls(extra):
                actions, markers = self._build_actions(calls, index, ts, rejected=None)
                parts.extend(markers)
                step["actions"] = actions
            if parts:
                step["content"] = parts
                self._push("u", ts, index, step=step)

    # ----------------------------------------------------------------- dispatch

    def _feed(self, index: int, message: Mapping[str, Any]) -> None:
        role = str(message.get("role") or "").lower()
        if message.get("object") == "response":
            self._emit_agent_step(message, index, self._ts(message))
        elif message.get("type") == "function_call_output":
            self._emit_result(message, index, non_empty_str(message.get("call_id")))
        elif role == "tool":
            self._emit_result(message, index, non_empty_str(message.get("tool_call_id")))
        elif role == "assistant":
            self._emit_agent_step(message, index, self._ts(message))
        elif role == "system":
            if parts := content_parts(message.get("content")):
                self._push(
                    "s", self._ts(message), index, step={"source": "system", "content": parts}
                )
        elif role == "exit":
            self._exit = message
        elif role == "user":
            self._emit_user(message, index)

    def _emit_exit(self) -> None:
        """Emit the trajectory status from the ``exit`` message or ``info.exit_status``."""
        exit_message = self._exit or {}
        extra = mapping(exit_message.get("extra"))
        exit_status = non_empty_str(extra.get("exit_status")) or non_empty_str(
            self._info.get("exit_status")
        )
        if not exit_status:
            # mini-swe-agent saves after every step, so a log without an exit status is a
            # run that has not ended. Consolidation derives its status from the last step.
            return
        status = map_exit_status(
            exit_status.strip(),
            step_limit=mapping(self._config.get("agent")).get("step_limit"),
            api_calls=mapping(self._info.get("model_stats")).get("api_calls"),
        )
        patch: dict[str, Any] = {"status": status}
        if status in ("failed", "cancelled"):
            text = (
                non_empty_str(extra.get("exception_str"))
                or parts_text(content_parts(exit_message.get("content"))).strip()
                or exit_status
            )
            patch["error"] = {
                "code": exit_status.strip(),
                "message": str(text).strip()[:_ERROR_MESSAGE_LIMIT],
            }
        self._push("end", self._ts(exit_message), trajectory=patch)

    def translate(self) -> list[dict[str, Any]]:
        """Translate the document into ATIF v2.0 ``EventRecord`` dictionaries."""
        self._emit_header()
        for index, message in enumerate(self._messages):
            if isinstance(message, Mapping):
                self._feed(index, message)
        self._emit_exit()
        return list(self._events)


def translate_mini_swe_agent_to_atif_events(
    raw_data: str | bytes | Mapping[str, Any],
    *,
    filename: str = "",
    session_id: str = "",
    trajectory_id: str = "",
) -> list[dict[str, Any]]:
    """Translate a mini-swe-agent trajectory document into ATIF v2.0 event records.

    Input that is not a mini-swe-agent document yields no events. A document in a format
    that this adapter does not read (format 1, or a later major format) raises
    :class:`~atif.errors.UnsupportedFormatError`.
    """
    if isinstance(raw_data, Mapping):
        document: Mapping[str, Any] | None = raw_data if is_trajectory_document(raw_data) else None
    else:
        document = load_trajectory_document(decode_raw_text(raw_data))
    if document is None:
        return []
    trajectory_format = document.get("trajectory_format")
    if not is_supported_format(trajectory_format):
        raise UnsupportedFormatError(
            f"mini-swe-agent trajectory format {trajectory_format!r} is not supported: "
            "this adapter reads format 'mini-swe-agent-1.1' (mini-swe-agent 2.0 and later)."
        )
    resolved = derive_session_id(explicit_id=session_id, filename=filename, document=document)
    return MiniSweAgentTranslator(
        document, session_id=resolved, trajectory_id=trajectory_id
    ).translate()


def translate_mini_swe_agent(
    raw_data: str | bytes | Mapping[str, Any],
    *,
    filename: str = "",
    session_id: str = "",
    trajectory_id: str = "",
    bundle: bool = True,
    self_contained: bool = False,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Translate a mini-swe-agent trajectory document into a consolidated ATIF v2.0 document.

    Returns an :class:`~atif.v2.AtifTrajectoriesDocument` when ``bundle=True``, or
    a single :class:`~atif.v2.TrajectoryWithSteps` when ``bundle=False``.
    """
    events = translate_mini_swe_agent_to_atif_events(
        raw_data, filename=filename, session_id=session_id, trajectory_id=trajectory_id
    )
    return consolidate_events(events, bundle=bundle, self_contained=self_contained)


__all__ = [
    "MiniSweAgentTranslator",
    "translate_mini_swe_agent",
    "translate_mini_swe_agent_to_atif_events",
]

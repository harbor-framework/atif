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

"""ATIF v2.0 event translator for Google Antigravity CLI logs."""

from __future__ import annotations

import datetime as dt
import json
import mimetypes
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from atif.adapters._common import consolidate_events
from atif.adapters._common._helpers import EPOCH_ISO, first_present, safe_int, safe_optional_int
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import (
    exit_code_canonical,
    normalize_token_metrics,
    parse_tool_args,
)

from .parser import (
    INTERNAL_STEP_TYPES,
    decode_raw_text,
    derive_session_id,
    load_legacy_session,
    load_step_transcript,
    normalize_agy_timestamp,
    parse_tool_header_timestamps,
    unwrap_user_request,
)

if TYPE_CHECKING:
    from atif.v2 import AtifTrajectoriesDocument, TrajectoryWithSteps

AGENT_NAME = "antigravity-cli"
_CANCELLED_STATUSES = frozenset({"CANCELED", "CANCELLED"})
_ERROR_STATUSES = frozenset({"ERROR", "FAILED", "CANCELED", "CANCELLED", "INVALID"})


@dataclass
class _PendingCall:
    action_id: str
    raw_call_id: str
    tool_name: str
    canonical_type: str | None
    action_decl: dict[str, Any]


def _extract_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    if isinstance(value, Mapping):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _extract_error_message(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        for key in ("message", "error", "short_error", "detail"):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _media_part_type(mime: str) -> str:
    low = mime.lower()
    if low.startswith("image/"):
        return "image"
    if low.startswith("audio/"):
        return "audio"
    if low.startswith("video/"):
        return "video"
    return "document"


def _infer_media_type(uri: str, raw_mime: str) -> str:
    if raw_mime:
        return raw_mime
    guessed, _ = mimetypes.guess_type(uri)
    return guessed or "application/octet-stream"


def _extract_media_parts(raw_media: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_media, Sequence) or isinstance(raw_media, (str, bytes)):
        return []
    parts: list[dict[str, Any]] = []
    for item in raw_media:
        if not isinstance(item, Mapping):
            continue
        uri = str(item.get("uri") or item.get("url") or item.get("path") or "").strip()
        if not uri:
            continue
        raw_mime = str(item.get("mime_type") or item.get("media_type") or "").strip()
        mime = _infer_media_type(uri, raw_mime)
        parts.append(
            {
                "type": _media_part_type(mime),
                "source": {"uri": uri, "media_type": mime},
            }
        )
    return parts


def _parse_iso_dt(ts: str) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed
    except ValueError:
        return None


def _clamp_end_time(start_time: str, end_time: str) -> str:
    if not start_time:
        return end_time
    if not end_time:
        return start_time
    s_dt = _parse_iso_dt(start_time)
    e_dt = _parse_iso_dt(end_time)
    if s_dt is not None and e_dt is not None and e_dt < s_dt:
        return start_time
    return end_time


def _extract_step_metrics(record: Mapping[str, Any]) -> dict[str, int] | None:
    """Normalize per-step token usage from agy step-transcript fields or Gemini usage dicts."""
    usage = record.get("usage") or record.get("token_usage")
    src: Mapping[str, Any] = usage if isinstance(usage, Mapping) and usage else record

    if any(
        k in src
        for k in (
            "promptTokenCount",
            "candidatesTokenCount",
            "thoughtsTokenCount",
            "toolUsePromptTokenCount",
            "cachedContentTokenCount",
        )
    ):
        prompt = max(0, safe_int(src.get("promptTokenCount")))
        tool_prompt = max(0, safe_int(src.get("toolUsePromptTokenCount")))
        cand = max(0, safe_int(src.get("candidatesTokenCount")))
        thoughts = max(0, safe_int(src.get("thoughtsTokenCount")))
        cached = max(0, safe_int(src.get("cachedContentTokenCount")))
        return normalize_token_metrics(
            prompt + tool_prompt,
            cand + thoughts,
            cache_read=cached if ("cachedContentTokenCount" in src or cached > 0) else None,
            reasoning=thoughts if ("thoughtsTokenCount" in src or thoughts > 0) else None,
        )

    raw_in = first_present(src, "input_tokens", "prompt_tokens")
    raw_out = first_present(src, "output_tokens", "completion_tokens")
    raw_cache = first_present(src, "cache_read_tokens", "cached_tokens")
    raw_cache_write = first_present(src, "cache_write_tokens")
    raw_reas = first_present(src, "reasoning_tokens", "thoughts_tokens")
    if all(v is None for v in (raw_in, raw_out, raw_cache, raw_cache_write, raw_reas)):
        return None

    in_val = max(0, safe_int(raw_in)) if raw_in is not None else None
    out_val = max(0, safe_int(raw_out)) if raw_out is not None else None
    cr_val = max(0, safe_int(raw_cache)) if raw_cache is not None else None
    cw_val = max(0, safe_int(raw_cache_write)) if raw_cache_write is not None else None
    reas_val = max(0, safe_int(raw_reas)) if raw_reas is not None else None

    # In agy transcripts and stream-json usage, `cache_read_tokens` is disjoint from
    # `input_tokens`, while ATIF v2.0 `input_tokens` is inclusive of cache hits.
    is_inclusive = ("total_tokens" in src) or ("prompt_tokens" in src and "input_tokens" not in src)
    return normalize_token_metrics(
        in_val,
        out_val,
        cache_read=cr_val,
        cache_write=cw_val,
        reasoning=reas_val,
        additive_cache=not is_inclusive,
    )


def _to_branch(after_event_id: str | None) -> dict[str, str]:
    if after_event_id is None:
        return {"reason": "rewind"}
    return {"reason": "rewind", "after_event_id": after_event_id}


class _EventStreamBuilder:
    """Common deterministic event builder shared by step-transcript and legacy translators."""

    def __init__(self, *, session_id: str, trajectory_id: str) -> None:
        self.session_id = session_id
        self.trajectory_id = trajectory_id
        self.model = ""
        self.header_emitted = False
        self.first_ts = ""
        self.last_ts = ""
        self.max_ts = ""
        self.empty_ts_events: list[dict[str, Any]] = []
        self.seen_action_ids: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self._seq = 0

    def next_event_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def unique_action_id(self, base_id: str) -> str:
        clean = base_id.strip() or self.next_event_id("agy-call")
        if clean not in self.seen_action_ids:
            self.seen_action_ids.add(clean)
            return clean
        suffix = 2
        while f"{clean}#{suffix}" in self.seen_action_ids:
            suffix += 1
        deduped = f"{clean}#{suffix}"
        self.seen_action_ids.add(deduped)
        return deduped

    def observe_ts(self, raw_ts: Any) -> str:
        norm = normalize_agy_timestamp(raw_ts)
        if norm:
            if not self.first_ts:
                self.first_ts = norm
                self._backfill_empty_ts(norm)
            self.last_ts = norm
            self.max_ts = _clamp_end_time(self.max_ts, norm) if self.max_ts else norm
            return norm
        return self.max_ts or self.last_ts or self.first_ts or ""

    def _backfill_empty_ts(self, fill_ts: str) -> None:
        for rec in self.empty_ts_events:
            ev = rec["event"]
            ev["timestamp"] = fill_ts
            step = ev.get("step")
            if isinstance(step, dict):
                for act in step.get("actions") or ():
                    if isinstance(act, dict) and not act.get("start_time"):
                        act["start_time"] = fill_ts
            act = ev.get("action")
            if isinstance(act, dict):
                if not act.get("end_time"):
                    act["end_time"] = fill_ts
                if act.get("start_time") and act.get("end_time"):
                    act["end_time"] = _clamp_end_time(str(act["start_time"]), str(act["end_time"]))
        self.empty_ts_events.clear()

    def emit(self, prefix: str, ts: str, **payload: Any) -> dict[str, Any]:
        eff_ts = ts or self.max_ts or self.last_ts or self.first_ts
        rec = make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=self.next_event_id(prefix),
            timestamp=eff_ts,
            **payload,
        )
        self.events.append(rec)
        if not eff_ts:
            self.empty_ts_events.append(rec)
        return rec

    def ensure_header(self, ts: str, *, model: str = "") -> None:
        if not self.header_emitted:
            agent: dict[str, Any] = {"name": AGENT_NAME}
            if model:
                self.model = model
                agent["model"] = {"name": model}
            self.emit("agy-init", ts, trajectory={"agent": agent})
            self.header_emitted = True
        elif model and not self.model:
            self.model = model
            self.emit("agy-model", ts, trajectory={"agent": {"model": {"name": model}}})

    def finalize(self, *, status: str = "completed") -> list[dict[str, Any]]:
        if not self.events:
            return []
        if self.empty_ts_events:
            self._backfill_empty_ts(self.first_ts or EPOCH_ISO)
        end_ts = self.max_ts or self.last_ts or self.first_ts or EPOCH_ISO
        self.emit(
            "agy-end",
            end_ts,
            trajectory={"status": status},
        )
        return self.events


def _translate_step_transcript(
    records: Sequence[Mapping[str, Any]],
    *,
    session_id: str,
    trajectory_id: str,
) -> list[dict[str, Any]]:
    builder = _EventStreamBuilder(session_id=session_id, trajectory_id=trajectory_id)
    pending_calls: deque[_PendingCall] = deque()
    user_inputs = []
    terminal_status = "completed"

    for rec in records:
        rec_type = str(rec.get("type") or "").upper()
        if rec_type in INTERNAL_STEP_TYPES:
            continue
        source_upper = str(rec.get("source") or "").upper()
        ts = builder.observe_ts(rec.get("created_at") or rec.get("timestamp"))
        step_index = rec.get("step_index")
        raw_content = _extract_text(rec.get("content"))
        media_parts = _extract_media_parts(rec.get("media"))

        if rec_type == "USER_INPUT":
            after_event_id = builder.events[-1]["event"]["event_id"] if builder.events else None
            branch = None
            while user_inputs and user_inputs[-1]["step_index"] >= step_index:
                after_event_id = user_inputs.pop()["after_event_id"]
                branch = _to_branch(after_event_id)
            user_inputs.append({"step_index": step_index, "after_event_id": after_event_id})
            builder.ensure_header(ts)
            pending_calls.clear()
            text = unwrap_user_request(raw_content)
            content_parts: list[dict[str, Any]] = []
            if text or not media_parts:
                content_parts.append({"type": "text", "text": text})
            content_parts.extend(media_parts)
            builder.emit(
                "agy-user", ts, branch=branch, step={"source": "user", "content": content_parts}
            )
            terminal_status = "completed"
            continue

        if rec_type == "PLANNER_RESPONSE":
            rec_model = str(rec.get("model") or "").strip()
            thinking = _extract_text(rec.get("thinking")).strip()
            err_msg = _extract_error_message(rec.get("error"))
            status = str(rec.get("status") or "").upper()
            cancelled = status in _CANCELLED_STATUSES
            errored = status in _ERROR_STATUSES or bool(err_msg)
            metrics = _extract_step_metrics(rec)
            raw_calls = rec.get("tool_calls")

            content_parts = []
            if thinking:
                content_parts.append({"type": "reasoning", "reasoning": {"text": thinking}})
            if raw_content:
                content_parts.append({"type": "text", "text": raw_content})
            content_parts.extend(media_parts)

            actions: list[dict[str, Any]] = []
            new_pending: list[_PendingCall] = []
            if isinstance(raw_calls, list):
                for call_idx, raw_call in enumerate(raw_calls):
                    if not isinstance(raw_call, Mapping):
                        continue
                    raw_id = str(
                        first_present(raw_call, "id", "call_id", "tool_call_id") or ""
                    ).strip()
                    default_id = f"antigravity-cli-{step_index}-{call_idx}"
                    action_id = builder.unique_action_id(raw_id or default_id)
                    tool_name = str(
                        first_present(raw_call, "name", "function_name") or "unknown"
                    ).strip()
                    raw_args = first_present(raw_call, "args", "arguments")
                    args_dict = parse_tool_args(raw_args, non_str_key="value")
                    canonical = canonicalize_action(tool_name, args_dict)

                    content_parts.append({"type": "action", "action_id": action_id})
                    act_obj: dict[str, Any] = {
                        "action_id": action_id,
                        "type": "tool",
                        "name": tool_name,
                        "arguments": args_dict,
                    }
                    if canonical is not None:
                        act_obj["canonical"] = canonical
                    if ts:
                        act_obj["start_time"] = ts
                    actions.append(act_obj)
                    new_pending.append(
                        _PendingCall(
                            action_id=action_id,
                            raw_call_id=raw_id,
                            tool_name=tool_name,
                            canonical_type=(
                                str(canonical.get("type"))
                                if isinstance(canonical, Mapping)
                                else None
                            ),
                            action_decl=act_obj,
                        )
                    )

            has_body = bool(content_parts or actions or errored)
            if not has_body and not metrics:
                continue

            builder.ensure_header(ts, model=rec_model)
            if not has_body and metrics:
                # Minimal metrics-only agent step patch preserves any pending tool calls.
                builder.emit("agy-metrics", ts, step={"source": "agent", "metrics": metrics})
                continue

            # Scope positional tool-result matching to the latest planner response.
            pending_calls = deque(new_pending)

            if actions:
                stop_reason = "tools"
            elif cancelled:
                stop_reason = "cancelled"
            elif errored:
                stop_reason = "errored"
            else:
                stop_reason = "completed"
            agent_step: dict[str, Any] = {
                "source": "agent",
                "stop_reason": stop_reason,
            }
            if rec_model:
                agent_step["model"] = {"name": rec_model}
            if content_parts:
                agent_step["content"] = content_parts
            if actions:
                agent_step["actions"] = actions
            if metrics:
                agent_step["metrics"] = metrics
            if errored and err_msg:
                agent_step["error"] = {"message": err_msg}
            builder.emit("agy-agent", ts, step=agent_step)
            terminal_status = "cancelled" if cancelled else ("failed" if errored else "completed")
            continue

        # Tool result step paired to a pending planner tool call (explicit ID or FIFO).
        explicit_call_id = str(first_present(rec, "tool_call_id", "call_id") or "").strip()
        matched: _PendingCall | None = None
        if explicit_call_id:
            for candidate in list(pending_calls):
                if explicit_call_id in (candidate.action_id, candidate.raw_call_id):
                    matched = candidate
                    pending_calls.remove(candidate)
                    break
        elif (
            pending_calls
            and source_upper != "SYSTEM_SDK"
            and rec_type not in ("SYSTEM_MESSAGE", "ERROR_MESSAGE")
        ):
            matched = pending_calls.popleft()

        err_msg = _extract_error_message(rec.get("error"))
        status = str(rec.get("status") or "").upper()
        exit_code = safe_optional_int(first_present(rec, "exit_code", "exitCode"))
        error_code = safe_optional_int(rec.get("error_code"))
        is_errored = (
            rec_type == "ERROR_MESSAGE"
            or status in _ERROR_STATUSES
            or rec.get("is_error") is True
            or bool(err_msg)
            or (error_code is not None and error_code != 0)
            or (exit_code is not None and exit_code != 0)
        )

        if matched is not None:
            builder.ensure_header(ts)
            hdr_created, hdr_completed, body = parse_tool_header_timestamps(raw_content)
            if hdr_created:
                builder.observe_ts(hdr_created)
            if hdr_completed:
                builder.observe_ts(hdr_completed)
            emitted_start = str(matched.action_decl.get("start_time") or "")
            start_ts = emitted_start or hdr_created or ts
            end_ts = _clamp_end_time(start_ts, hdr_completed or ts or start_ts)
            output_parts: list[dict[str, Any]] = []
            text_out = body or err_msg
            if text_out:
                output_parts.append({"type": "text", "text": text_out})
            output_parts.extend(media_parts)

            act_patch: dict[str, Any] = {
                "action_id": matched.action_id,
                "errored": is_errored,
            }
            if output_parts:
                act_patch["output"] = output_parts
            if is_errored:
                act_patch["error"] = {"message": err_msg or f"{matched.tool_name} failed"}
            if end_ts:
                act_patch["end_time"] = end_ts
            can_patch = exit_code_canonical(matched.canonical_type, exit_code)
            if can_patch is not None:
                act_patch["canonical"] = can_patch
            builder.emit("agy-tool", end_ts or ts, action=act_patch)
            terminal_status = "failed" if is_errored else "completed"
            continue

        # Actionable standalone system/error record once pending tool calls are consumed.
        if source_upper == "SYSTEM_SDK":
            continue
        if raw_content or err_msg or media_parts or is_errored:
            builder.ensure_header(ts)
            sys_parts: list[dict[str, Any]] = []
            sys_text = raw_content or err_msg or f"{rec_type or 'STEP'} failed"
            if sys_text:
                sys_parts.append({"type": "text", "text": sys_text})
            sys_parts.extend(media_parts)
            sys_step: dict[str, Any] = {"source": "system", "content": sys_parts}
            if is_errored:
                sys_step["error"] = {"message": err_msg or sys_text}
            builder.emit("agy-sys", ts, step=sys_step)
            terminal_status = "failed" if is_errored else "completed"

    return builder.finalize(status=terminal_status)


def _extract_legacy_tool_output(raw_results: Any) -> tuple[list[dict[str, Any]], str]:
    """Extract ATIF output ContentParts and optional error text from legacy `toolCalls[].result`."""
    if not isinstance(raw_results, list):
        return [], ""
    text_chunks: list[str] = []
    media_parts: list[dict[str, Any]] = []
    err_msg = ""
    for res_item in raw_results:
        if isinstance(res_item, str) and res_item:
            text_chunks.append(res_item)
            continue
        if not isinstance(res_item, Mapping):
            continue
        func_resp = res_item.get("functionResponse")
        if isinstance(func_resp, Mapping):
            resp = func_resp.get("response")
            if isinstance(resp, Mapping):
                output = resp.get("output")
                if output is not None:
                    text_chunks.append(
                        output
                        if isinstance(output, str)
                        else json.dumps(output, ensure_ascii=False)
                    )
                resp_err = _extract_error_message(resp.get("error"))
                if resp_err:
                    err_msg = err_msg or resp_err
                    if output is None:
                        text_chunks.append(resp_err)
            parts = func_resp.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if not isinstance(part, Mapping):
                        continue
                    inline = part.get("inlineData")
                    if isinstance(inline, Mapping):
                        data = str(inline.get("data") or "").strip()
                        mime = str(inline.get("mimeType") or "image/png").strip()
                        if data:
                            media_parts.append(
                                {
                                    "type": _media_part_type(mime),
                                    "source": {
                                        "media_type": mime,
                                        "uri": f"data:{mime};base64,{data}",
                                    },
                                }
                            )
        elif res_item.get("output") is not None:
            out_val = res_item["output"]
            text_chunks.append(
                out_val if isinstance(out_val, str) else json.dumps(out_val, ensure_ascii=False)
            )

    out_parts: list[dict[str, Any]] = []
    joined = "\n".join(c for c in text_chunks if c)
    if joined:
        out_parts.append({"type": "text", "text": joined})
    out_parts.extend(media_parts)
    return out_parts, err_msg


def _translate_legacy_session(
    session_data: Mapping[str, Any],
    *,
    session_id: str,
    trajectory_id: str,
) -> list[dict[str, Any]]:
    messages = session_data.get("messages")
    if not isinstance(messages, list) or not messages:
        return []

    builder = _EventStreamBuilder(session_id=session_id, trajectory_id=trajectory_id)
    last_step_errored = False

    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        msg_type = str(msg.get("type") or "").lower()
        ts = builder.observe_ts(msg.get("timestamp"))

        if msg_type == "user":
            builder.ensure_header(ts)
            raw_content = msg.get("content")
            if (
                isinstance(raw_content, list)
                and raw_content
                and all(
                    isinstance(p, Mapping)
                    and "functionResponse" in p
                    and not str(p.get("text") or "").strip()
                    for p in raw_content
                )
            ):
                continue
            text = _extract_text(raw_content)
            builder.emit(
                "agy-user",
                ts,
                step={"source": "user", "content": [{"type": "text", "text": text}]},
            )
            last_step_errored = False
            continue

        if msg_type != "gemini":
            continue

        model_name = str(msg.get("model") or "").strip()
        builder.ensure_header(ts, model=model_name)

        content_parts: list[dict[str, Any]] = []
        thoughts = msg.get("thoughts")
        if isinstance(thoughts, list):
            thought_lines: list[str] = []
            for th in thoughts:
                if not isinstance(th, Mapping):
                    continue
                subj = str(th.get("subject") or "").strip()
                desc = str(th.get("description") or "").strip()
                if subj and desc:
                    thought_lines.append(f"{subj}: {desc}")
                elif desc or subj:
                    thought_lines.append(desc or subj)
            if thought_lines:
                content_parts.append(
                    {"type": "reasoning", "reasoning": {"text": "\n".join(thought_lines)}}
                )

        body = _extract_text(msg.get("content"))
        if body:
            content_parts.append({"type": "text", "text": body})

        actions: list[dict[str, Any]] = []
        completion_patches: list[tuple[str, dict[str, Any]]] = []
        raw_tcs = msg.get("toolCalls")
        if isinstance(raw_tcs, list):
            for tc in raw_tcs:
                if not isinstance(tc, Mapping):
                    continue
                action_id = builder.unique_action_id(str(tc.get("id") or "").strip())
                tool_name = str(tc.get("name") or "unknown").strip()
                args_dict = parse_tool_args(tc.get("args"), non_str_key="value")
                canonical = canonicalize_action(tool_name, args_dict)

                content_parts.append({"type": "action", "action_id": action_id})
                act_decl: dict[str, Any] = {
                    "action_id": action_id,
                    "type": "tool",
                    "name": tool_name,
                    "arguments": args_dict,
                }
                if canonical is not None:
                    act_decl["canonical"] = canonical
                if ts:
                    act_decl["start_time"] = ts
                actions.append(act_decl)

                out_parts, err_msg = _extract_legacy_tool_output(tc.get("result"))
                if not out_parts and tc.get("resultDisplay") is not None:
                    display = _extract_text(tc.get("resultDisplay"))
                    if display:
                        out_parts.append({"type": "text", "text": display})
                tc_status = str(tc.get("status") or "").lower()
                errored = tc_status in ("error", "failed", "cancelled", "canceled") or bool(err_msg)
                if (
                    out_parts
                    or errored
                    or tc_status in ("success", "completed", "ok")
                    or tc.get("result") is not None
                ):
                    tc_ts = builder.observe_ts(tc.get("timestamp")) or ts
                    if not act_decl.get("start_time") and (ts or builder.first_ts):
                        act_decl["start_time"] = ts or builder.first_ts
                    start_ts = str(act_decl.get("start_time") or ts or builder.first_ts or "")
                    end_ts = _clamp_end_time(start_ts, tc_ts)
                    patch: dict[str, Any] = {"action_id": action_id, "errored": errored}
                    if out_parts:
                        patch["output"] = out_parts
                    if errored:
                        patch["error"] = {
                            "message": err_msg or f"{tool_name} {tc_status or 'failed'}"
                        }
                    if end_ts:
                        patch["end_time"] = end_ts
                    completion_patches.append((end_ts or ts, patch))

        metrics: dict[str, int] | None = None
        tokens = msg.get("tokens")
        if isinstance(tokens, Mapping) and tokens:
            inp = max(0, safe_int(tokens.get("input")))
            out = max(0, safe_int(tokens.get("output")))
            cached = max(0, safe_int(tokens.get("cached")))
            th_tok = max(0, safe_int(tokens.get("thoughts")))
            tool_tok = max(0, safe_int(tokens.get("tool")))
            metrics = normalize_token_metrics(
                inp,
                out + th_tok + tool_tok,
                cache_read=cached if ("cached" in tokens or cached > 0) else None,
                reasoning=th_tok if ("thoughts" in tokens or th_tok > 0) else None,
            )

        agent_step: dict[str, Any] = {
            "source": "agent",
            "stop_reason": "tools" if actions else "completed",
        }
        if model_name:
            agent_step["model"] = {"name": model_name}
        if content_parts:
            agent_step["content"] = content_parts
        if actions:
            agent_step["actions"] = actions
        if metrics:
            agent_step["metrics"] = metrics
        step_ts = ts or builder.first_ts
        builder.emit("agy-agent", step_ts, step=agent_step)

        for comp_ts, patch in completion_patches:
            builder.emit("agy-tool", comp_ts, action=patch)
        last_step_errored = any(bool(patch.get("errored")) for _, patch in completion_patches)

    return builder.finalize(status="failed" if last_step_errored else "completed")


def translate_antigravity_cli_to_atif_events(
    raw_data: str | bytes,
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
) -> list[dict[str, Any]]:
    """Translate an Antigravity CLI step transcript or legacy session into ATIF v2.0 events."""
    text = decode_raw_text(raw_data)
    if not text.strip():
        return []

    step_records = load_step_transcript(text)
    if step_records is not None:
        resolved_sid = derive_session_id(
            explicit_id=session_id,
            filename=filename,
            raw_text=text,
        )
        resolved_tid = trajectory_id.strip() or resolved_sid
        return _translate_step_transcript(
            step_records,
            session_id=resolved_sid,
            trajectory_id=resolved_tid,
        )

    legacy = load_legacy_session(text)
    if legacy is not None:
        raw_sid = str(legacy.get("sessionId") or "").strip()
        resolved_sid = derive_session_id(
            explicit_id=session_id or raw_sid,
            filename=filename,
            raw_text=text,
        )
        resolved_tid = trajectory_id.strip() or resolved_sid
        return _translate_legacy_session(
            legacy,
            session_id=resolved_sid,
            trajectory_id=resolved_tid,
        )

    return []


def translate_antigravity_cli(
    raw_data: str | bytes,
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    bundle: bool = True,
    self_contained: bool = False,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Translate an Antigravity CLI log into a consolidated ATIF v2.0 document."""
    events = translate_antigravity_cli_to_atif_events(
        raw_data,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
    )
    return consolidate_events(events, bundle=bundle, self_contained=self_contained)

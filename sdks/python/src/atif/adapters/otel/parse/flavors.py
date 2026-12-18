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

"""Ecosystem OTel GenAI flavor decoders: OpenInference, OpenLLMetry/Traceloop, Vercel AI."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common.normalize import parse_optional_bool

from .msg_norm import normalize_genai_message, normalize_message_list, parts_to_tool_response
from .parts import normalize_role, parse_tool_args
from .reasoning import build_media_content_part, data_uri_mime, promote_implicit_reasoning
from .salvage import attr_get, attr_str, decode_payload, is_pure_digits, sanitize_json_value


def _collect_openinference_multimodal(slot: Mapping[str, Any], parts: list[dict[str, Any]]) -> None:
    by_content: dict[int, dict[str, Any]] = {}
    for fk, fv in slot.items():
        if not fk.startswith("contents."):
            continue
        rest = fk[len("contents.") :]
        ci, _, ctail = rest.partition(".")
        if not is_pure_digits(ci):
            continue
        leaf = ctail.removeprefix("message_content.")
        by_content.setdefault(int(ci), {})[leaf] = fv
    for idx in sorted(by_content):
        cf = by_content[idx]
        txt = cf.get("text")
        if isinstance(txt, str) and txt.strip():
            parts.append({"text": txt.strip()})
            continue
        img_url = cf.get("image.image.url") or cf.get("image.url")
        if isinstance(img_url, str) and img_url.strip():
            url = img_url.strip()
            mime = data_uri_mime(url) or "image/png"
            parts.append(build_media_content_part(mime, uri=url))


def _collect_indexed_tool_calls(slot: Mapping[str, Any]) -> list[dict[str, Any]]:
    by_tc: dict[int, dict[str, Any]] = {}
    for sk, sv in slot.items():
        if not sk.startswith("tool_calls."):
            continue
        rest = sk[len("tool_calls.") :]
        ti, _, ttail = rest.partition(".")
        if not is_pure_digits(ti):
            continue
        leaf = ttail.removeprefix("tool_call.")
        by_tc.setdefault(int(ti), {})[leaf] = sv
    out: list[dict[str, Any]] = []
    for idx in sorted(by_tc):
        tc = by_tc[idx]
        name = str(tc.get("function.name") or tc.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "id": str(tc.get("id") or "").strip(),
                "function": {
                    "name": name,
                    "arguments": tc.get("function.arguments")
                    if "function.arguments" in tc
                    else tc.get("arguments"),
                },
            }
        )
    return out


def parse_indexed_messages(
    attrs: Mapping[str, Any],
    prefix: str,
    *,
    default_role: str,
    strip_message: bool,
    implicit_reasoning: bool = True,
) -> list[dict[str, Any]]:
    """Parses OpenInference (`strip_message=True`) or OpenLLMetry indexed message attributes."""
    base = prefix if prefix.endswith(".") else f"{prefix}."
    buckets: dict[int, dict[str, Any]] = {}
    for k, v in attrs.items():
        norm_k = k.removeprefix("gcp.label.")
        if not norm_k.startswith(base):
            continue
        rest = norm_k[len(base) :]
        head, _, tail = rest.partition(".")
        if not is_pure_digits(head) or not tail:
            continue
        field = tail.removeprefix("message.") if strip_message else tail
        slot = buckets.setdefault(int(head), {})
        if k == norm_k or field not in slot:
            slot[field] = v
    if not buckets:
        return []

    messages: list[dict[str, Any]] = []
    for idx in sorted(buckets):
        slot = buckets[idx]
        role = str(slot.get("role") or default_role).strip().lower()
        msg_raw: dict[str, Any] = {"role": role, "content": slot.get("content")}
        for opt_k in ("tool_call_id", "name", "finish_reason"):
            if slot.get(opt_k) is not None:
                msg_raw[opt_k] = slot[opt_k]
        tcs = _collect_indexed_tool_calls(slot)
        if tcs:
            msg_raw["tool_calls"] = tcs
        oi_parts: list[dict[str, Any]] = []
        if strip_message:
            _collect_openinference_multimodal(slot, oi_parts)
        norm_opt = normalize_genai_message(msg_raw, implicit_reasoning=implicit_reasoning)
        if norm_opt is None:
            if not oi_parts:
                continue
            norm: dict[str, Any] = {
                "role": normalize_role(role, default=default_role),
                "parts": list(oi_parts),
                "tool_calls": [],
                "tool_responses": [],
                "tool_response": None,
                "finish_reason": slot.get("finish_reason"),
            }
            if implicit_reasoning:
                promote_implicit_reasoning(norm)
        else:
            norm = norm_opt
            if oi_parts:
                norm["parts"].extend(oi_parts)
        if norm["role"] == "tool" and not norm["tool_responses"] and norm["parts"]:
            raw_err = (
                slot.get("is_error") if slot.get("is_error") is not None else slot.get("errored")
            )
            parsed_err = parse_optional_bool(raw_err)
            norm["tool_responses"].append(
                {
                    "id": str(slot.get("tool_call_id") or slot.get("id") or "").strip(),
                    "name": str(slot.get("name") or "").strip(),
                    "response": sanitize_json_value(parts_to_tool_response(norm["parts"], "")),
                    "errored": parsed_err if parsed_err is not None else bool(raw_err),
                }
            )
            norm["tool_response"] = norm["tool_responses"][0]
            norm["parts"] = []
        if norm["parts"] or norm["tool_calls"] or norm["tool_responses"]:
            messages.append(norm)
    return messages


def extract_indexed_messages(
    maps: Sequence[Mapping[str, Any]],
    *,
    openinference_prefix: str,
    openllmetry_prefix: str,
    default_role: str,
    implicit_reasoning: bool = True,
) -> tuple[list[dict[str, Any]], str] | None:
    """Returns `(messages, flavor)` from the first map with OpenInference or OpenLLMetry attrs."""
    for amap in maps:
        oi = parse_indexed_messages(
            amap,
            openinference_prefix,
            default_role=default_role,
            strip_message=True,
            implicit_reasoning=implicit_reasoning,
        )
        if oi:
            return oi, "openinference"
        ol = parse_indexed_messages(
            amap,
            openllmetry_prefix,
            default_role=default_role,
            strip_message=False,
            implicit_reasoning=implicit_reasoning,
        )
        if ol:
            return ol, "openllmetry"
    return None


def extract_openllmetry_finish_reason(maps: Sequence[Mapping[str, Any]]) -> str | None:
    """Extracts `gen_ai.completion.<i>.finish_reason` from OpenLLMetry attributes."""
    for amap in maps:
        by_idx: dict[int, str] = {}
        for k, v in amap.items():
            norm_k = k.removeprefix("gcp.label.")
            if not norm_k.startswith("gen_ai.completion.") or not norm_k.endswith(".finish_reason"):
                continue
            mid = norm_k[len("gen_ai.completion.") : -len(".finish_reason")]
            if is_pure_digits(mid) and isinstance(v, str) and v.strip():
                idx = int(mid)
                if k == norm_k or idx not in by_idx:
                    by_idx[idx] = v.strip()
        if by_idx:
            return by_idx[min(by_idx)]
    return None


def extract_vercel_ai_input(
    maps: Sequence[Mapping[str, Any]],
    *,
    implicit_reasoning: bool = True,
) -> tuple[list[dict[str, Any]], bool] | None:
    """Extracts Vercel AI SDK `ai.prompt.{system,messages}` / `ai.prompt` messages."""
    for amap in maps:
        msgs: list[dict[str, Any]] = []
        truncated = False
        sys_txt = attr_str(amap, ("ai.prompt.system",))
        if sys_txt:
            msgs.append(
                {
                    "role": "system",
                    "parts": [{"text": sys_txt}],
                    "tool_calls": [],
                    "tool_responses": [],
                    "tool_response": None,
                    "finish_reason": None,
                }
            )
        raw_msgs = decode_payload(attr_get(amap, "ai.prompt.messages"))
        if raw_msgs is not None:
            truncated |= raw_msgs.truncated
            msgs.extend(
                normalize_message_list(
                    raw_msgs.value, default_role="user", implicit_reasoning=implicit_reasoning
                )
            )
        else:
            raw_prompt = decode_payload(attr_get(amap, "ai.prompt"))
            if raw_prompt is not None:
                truncated |= raw_prompt.truncated
                val = raw_prompt.value
                if isinstance(val, Mapping):
                    p_sys = val.get("system")
                    if isinstance(p_sys, str) and p_sys.strip():
                        msgs.append(
                            {
                                "role": "system",
                                "parts": [{"text": p_sys.strip()}],
                                "tool_calls": [],
                                "tool_responses": [],
                                "tool_response": None,
                                "finish_reason": None,
                            }
                        )
                    if "messages" in val:
                        msgs.extend(
                            normalize_message_list(
                                val["messages"],
                                default_role="user",
                                implicit_reasoning=implicit_reasoning,
                            )
                        )
                    elif "prompt" in val:
                        msgs.extend(
                            normalize_message_list(
                                val["prompt"],
                                default_role="user",
                                implicit_reasoning=implicit_reasoning,
                            )
                        )
                else:
                    msgs.extend(
                        normalize_message_list(
                            val, default_role="user", implicit_reasoning=implicit_reasoning
                        )
                    )
        if msgs:
            return msgs, truncated
    return None


def extract_vercel_ai_output(
    maps: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], bool] | None:
    """Assembles Vercel AI SDK `ai.response.{reasoning,text,object,toolCalls}` into one message."""
    for amap in maps:
        parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        truncated = False
        rsn = attr_str(amap, ("ai.response.reasoning",))
        if rsn:
            parts.append({"type": "reasoning", "reasoning": {"text": rsn}})
        txt = attr_str(amap, ("ai.response.text",))
        if txt:
            parts.append({"text": txt})
        else:
            obj_val = attr_get(amap, "ai.response.object")
            if isinstance(obj_val, str) and obj_val.strip():
                parts.append({"text": obj_val.strip()})
            elif obj_val is not None and not isinstance(obj_val, str):
                parts.append({"text": json.dumps(obj_val, ensure_ascii=False, default=str)})

        tc_dec = decode_payload(attr_get(amap, "ai.response.toolCalls"))
        if tc_dec is not None:
            truncated |= tc_dec.truncated
            if isinstance(tc_dec.value, list):
                for item in tc_dec.value:
                    if not isinstance(item, Mapping):
                        continue
                    tname = str(item.get("toolName") or item.get("name") or "").strip()
                    if not tname:
                        continue
                    cid = str(item.get("toolCallId") or item.get("id") or "").strip()
                    raw_args = (
                        item.get("input")
                        if "input" in item
                        else (item.get("args") if "args" in item else item.get("arguments"))
                    )
                    tool_calls.append(
                        {"id": cid, "name": tname, "arguments": parse_tool_args(raw_args)}
                    )
        if parts or tool_calls:
            return (
                [
                    {
                        "role": "assistant",
                        "parts": parts,
                        "tool_calls": tool_calls,
                        "tool_responses": [],
                        "tool_response": None,
                        "finish_reason": attr_str(amap, ("ai.response.finishReason",)),
                    }
                ],
                truncated,
            )
    return None

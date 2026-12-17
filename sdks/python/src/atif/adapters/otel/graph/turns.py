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

"""Per-hop `last_user_turn` extraction, cumulative dedup, and subagent fallback user turns."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..parse.classify import SpanKind, classify_span
from ..parse.messages import FALLBACK_INPUT_KEYS, INPUT_ATTR_KEYS
from ..parse.msg_norm import normalize_message_list
from ..parse.parts import parse_tool_args
from ..parse.salvage import attr_get, attr_str, decode_payload, value_to_plain_text
from ..parse.span_model import OtelSpan
from .hop import Hop
from .scope import ScopeMap

_INVOCATION_KEYS = (
    "gcp.vertex.agent.invocation_id",
    "gen_ai.agent.invocation_id",
    "invocation_id",
)
_TOOL_ARG_KEYS = (
    "gen_ai.tool.call.arguments",
    "gcp.vertex.agent.tool_call_args",
    "tool.parameters",
    "tool.arguments",
    "ai.toolCall.args",
    "traceloop.entity.input",
    "gen_ai.input.messages",
    "input.value",
)


@dataclass(frozen=True)
class UserTurn:
    """One user turn extracted for an LLM hop or model-less subagent scope."""

    ns: int
    key: str
    text: str
    content: list[dict[str, Any]]
    opens_conversation: bool
    input_ref: str | None = None


@dataclass(frozen=True)
class HopTurn:
    """Deduplication key paired with its extracted `UserTurn`."""

    turn_key: str
    turn: UserTurn


def _is_tool_result_msg(msg: Mapping[str, Any]) -> bool:
    if msg.get("role") == "tool":
        return True
    has_tr = bool(msg.get("tool_responses") or msg.get("tool_response"))
    return has_tr and not (msg.get("parts") or [])


def _is_media_part(part: Mapping[str, Any]) -> bool:
    return "source" in part or part.get("type") in ("image", "audio", "video", "document")


def is_non_empty_user_msg(msg: Mapping[str, Any]) -> bool:
    """Returns True for a non-tool `role: user` message containing text, media, or data."""
    if msg.get("role") != "user" or _is_tool_result_msg(msg):
        return False
    for part in msg.get("parts") or []:
        if isinstance(part.get("text"), str) and part["text"].strip():
            return True
        if _is_media_part(part) or "data" in part:
            return True
    return False


def last_user_turn(
    input_msgs: Sequence[Mapping[str, Any]],
) -> tuple[str, int, list[dict[str, Any]], bool, bool] | None:
    """Isolates the actual user prompt from cumulative conversation history & context preambles.

    Returns `(text, user_ordinal, content_parts, opens_conversation, after_last_assistant)`.
    """
    user_ordinal = 0
    last_msg_idx: int | None = None
    last_asst_idx: int | None = None
    for idx, msg in enumerate(input_msgs):
        if msg.get("role") == "assistant":
            last_asst_idx = idx
        if is_non_empty_user_msg(msg):
            user_ordinal += 1
            last_msg_idx = idx
    if last_msg_idx is None:
        return None

    opens_conversation = not any(m.get("role") == "assistant" for m in input_msgs[:last_msg_idx])
    after_last_assistant = last_asst_idx is None or last_msg_idx > last_asst_idx
    last_parts = list(input_msgs[last_msg_idx].get("parts") or [])

    texts = [
        part["text"]
        for part in last_parts
        if isinstance(part.get("text"), str) and part["text"].strip()
    ]
    text = "\n\n".join(texts)

    content: list[dict[str, Any]] = []
    if text:
        content.append({"text": text})
    for part in last_parts:
        if _is_media_part(part) or ("data" in part and not text):
            content.append(dict(part))

    if not content:
        return None
    return text, user_ordinal, content, opens_conversation, after_last_assistant


def _hop_invocation_id(scopes: ScopeMap, scope_idx: int, hop: Hop) -> str | None:
    for sp in reversed(hop.group):
        inv = attr_str(sp.attrs, _INVOCATION_KEYS)
        if inv:
            return inv
    if 0 <= scope_idx < len(scopes.scopes):
        inv_sp = scopes.scopes[scope_idx].invoke
        if inv_sp is not None:
            return attr_str(inv_sp.attrs, _INVOCATION_KEYS)
    return None


def _scope_agent_input(
    spans: Sequence[OtelSpan],
    scopes: ScopeMap,
    scope_idx: int,
) -> list[dict[str, Any]] | None:
    agent_spans = [
        sp
        for sp in spans
        if classify_span(sp) == SpanKind.AGENT and scopes.of(sp.span_id) == scope_idx
    ]
    for keys in (INPUT_ATTR_KEYS, ("gcp.vertex.agent.llm_request",), FALLBACK_INPUT_KEYS):
        for sp in agent_spans:
            for key in keys:
                dec = decode_payload(attr_get(sp.attrs, key))
                if dec is not None:
                    msgs = normalize_message_list(dec.value, default_role="user")
                    if msgs:
                        return msgs
    return None


def _backfill_opening_user_turn(
    trace_id: str,
    scopes: ScopeMap,
    hops: Sequence[Hop],
    scope_idx: int,
    hop_ids: Sequence[int],
) -> HopTurn | None:
    if not hop_ids:
        return None
    first_hop = hops[hop_ids[0]]
    ns = max(0, first_hop.primary.start_ns - 1_000)
    key = first_hop.primary.span_id
    first_inv = _hop_invocation_id(scopes, scope_idx, first_hop)

    for hi in hop_ids[1:]:
        inp = hops[hi].content.input_msgs
        first_user = next((i for i, m in enumerate(inp) if is_non_empty_user_msg(m)), None)
        if first_user is None:
            continue
        next_asst = next(
            (i for i in range(first_user, len(inp)) if inp[i].get("role") == "assistant"),
            len(inp),
        )
        extracted = last_user_turn(inp[:next_asst])
        if extracted is None:
            continue
        text, ordinal, content, _, _ = extracted
        full = last_user_turn(inp)
        total_turns = full[1] if full is not None else ordinal
        later_inv = _hop_invocation_id(scopes, scope_idx, hops[hi])
        if total_turns == ordinal and first_inv and later_inv and first_inv != later_inv:
            continue
        inv_id = first_inv or (later_inv if total_turns == ordinal else None)
        turn_key = (
            f"inv:{trace_id}:{inv_id}#{ordinal}"
            if inv_id
            else f"txt:{trace_id}:{text.strip()}#{ordinal}"
        )
        return HopTurn(
            turn_key=turn_key,
            turn=UserTurn(ns=ns, key=key, text=text, content=content, opens_conversation=True),
        )
    return None


def _extract_tool_args_from_span(sp: OtelSpan) -> dict[str, Any]:
    for key in _TOOL_ARG_KEYS:
        val = attr_get(sp.attrs, key)
        if val is not None:
            parsed = parse_tool_args(val)
            if parsed:
                return parsed
    return {}


def subagent_fallback_user_turn(
    *,
    spans: Sequence[OtelSpan],
    scopes: ScopeMap,
    scope_idx: int,
    ns: int,
    key: str,
    action_of_tool: Mapping[str, tuple[str, dict[str, Any]]],
) -> UserTurn:
    """Fallback opening user turn for delegated or model-less subagent scopes."""
    ag_in = _scope_agent_input(spans, scopes, scope_idx)
    if ag_in:
        extracted = last_user_turn(ag_in)
        if extracted is not None:
            text, _, content, opens, _ = extracted
            return UserTurn(ns=ns, key=key, text=text, content=content, opens_conversation=opens)
    sc = scopes.scopes[scope_idx]
    if sc.parent_tool is not None:
        linked = action_of_tool.get(sc.parent_tool.span_id)
        args = linked[1] if linked is not None else _extract_tool_args_from_span(sc.parent_tool)
        if "request" in args or "query" in args:
            txt = value_to_plain_text(
                args.get("request") if "request" in args else args.get("query")
            )
        elif args:
            txt = json.dumps(args, ensure_ascii=False, default=str)
        else:
            txt = ""
        if txt.strip():
            return UserTurn(
                ns=ns,
                key=key,
                text=txt,
                content=[{"text": txt}],
                opens_conversation=True,
            )
    return UserTurn(ns=ns, key=key, text="", content=[{"text": ""}], opens_conversation=True)


def hop_user_turn(
    *,
    trace_id: str,
    spans: Sequence[OtelSpan],
    scopes: ScopeMap,
    hops: Sequence[Hop],
    scope_idx: int,
    hi: int,
    is_first_hop: bool,
    hop_ids: Sequence[int],
    action_of_tool: Mapping[str, tuple[str, dict[str, Any]]],
    is_trace_first_hop: bool | None = None,
) -> HopTurn | None:
    """Computes the deduplicated `HopTurn` for hop `hi` within `scope_idx`."""
    hop = hops[hi]
    ns = max(0, hop.primary.start_ns - 1_000)
    key = hop.primary.span_id
    inv_id = _hop_invocation_id(scopes, scope_idx, hop)
    first_in_trace = is_first_hop if is_trace_first_hop is None else is_trace_first_hop

    extracted = None
    if hop.content.input_msgs:
        extracted = last_user_turn(hop.content.input_msgs)
    elif first_in_trace:
        ag_in = _scope_agent_input(spans, scopes, scope_idx)
        if ag_in:
            extracted = last_user_turn(ag_in)

    if extracted is not None:
        text, ordinal, content, opens_conv, after_last_asst = extracted
        if not is_first_hop and not after_last_asst:
            return None
        turn_key = (
            f"inv:{trace_id}:{inv_id}#{ordinal}"
            if inv_id
            else f"txt:{trace_id}:{text.strip()}#{ordinal}"
        )
        return HopTurn(
            turn_key=turn_key,
            turn=UserTurn(
                ns=ns,
                key=key,
                text=text,
                content=content,
                opens_conversation=opens_conv,
            ),
        )

    ref_uri = hop.content.unresolved_refs.get("gen_ai.input.messages")
    if ref_uri:
        turn_key = f"inv:{trace_id}:{inv_id}" if inv_id else f"ref:{trace_id}:{ref_uri}"
        return HopTurn(
            turn_key=turn_key,
            turn=UserTurn(
                ns=ns,
                key=key,
                text="",
                content=[{"text": ""}],
                opens_conversation=is_first_hop,
                input_ref=ref_uri,
            ),
        )

    if is_first_hop:
        bf = _backfill_opening_user_turn(trace_id, scopes, hops, scope_idx, hop_ids)
        if bf is not None:
            return bf

    if is_first_hop and scope_idx > 0:
        return HopTurn(
            turn_key=f"sub:{trace_id}:{scope_idx}",
            turn=subagent_fallback_user_turn(
                spans=spans,
                scopes=scopes,
                scope_idx=scope_idx,
                ns=ns,
                key=key,
                action_of_tool=action_of_tool,
            ),
        )
    return None

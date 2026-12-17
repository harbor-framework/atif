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

"""Low-level OTel HTTP/gRPC/finish-reason error predicates, sentinels, and log error parsing."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from .classify import log_event_name
from .messages import extract_details_payload
from .salvage import attr_get, attr_int, attr_str
from .span_model import OtelSpan, ParsedOtelLogRecord

_GRPC_NAMES: tuple[str, ...] = (
    "CANCELLED",
    "UNKNOWN",
    "INVALID_ARGUMENT",
    "DEADLINE_EXCEEDED",
    "NOT_FOUND",
    "ALREADY_EXISTS",
    "PERMISSION_DENIED",
    "RESOURCE_EXHAUSTED",
    "FAILED_PRECONDITION",
    "ABORTED",
    "OUT_OF_RANGE",
    "UNIMPLEMENTED",
    "INTERNAL",
    "UNAVAILABLE",
    "DATA_LOSS",
    "UNAUTHENTICATED",
)
_GRPC_BY_NUM: Mapping[int, str] = MappingProxyType(
    {idx + 1: name for idx, name in enumerate(_GRPC_NAMES)}
)
_GRPC_NAME_SET: frozenset[str] = frozenset(_GRPC_NAMES)

ERROR_FINISH_REASONS: frozenset[str] = frozenset(
    {
        "MALFORMED_FUNCTION_CALL",
        "UNEXPECTED_TOOL_CALL",
        "TOO_MANY_TOOL_CALLS",
        "NO_IMAGE",
        "IMAGE_OTHER",
        "ERROR",
        "ERRORED",
        "FAILED",
    }
)

_GENERIC_SENTINEL_MESSAGES: frozenset[str] = frozenset(
    {
        "",
        "TOOL_ERROR",
        "ERROR",
        "UNKNOWN",
        "UNKNOWN ERROR",
        "FAILED",
        "INTERNAL",
        "INTERNAL ERROR",
        "SPAN FAILED",
        "LLM SPAN ERROR",
        "TOOL EXECUTION FAILED",
    }
)

_GENAI_CONTENT_LOG_EVENTS: frozenset[str] = frozenset(
    {
        "gen_ai.client.inference.operation.details",
        "gen_ai.system.message",
        "gen_ai.user.message",
        "gen_ai.assistant.message",
        "gen_ai.tool.message",
        "gen_ai.choice",
        "gen_ai.evaluation.result",
    }
)

_LOG_SEVERITY_RANK: Mapping[str, int] = MappingProxyType(
    {
        "EMERGENCY": 0,
        "FATAL": 0,
        "ALERT": 1,
        "CRITICAL": 2,
        "ERROR": 3,
    }
)

_TIMEOUT_CODE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:timed?\s+out|timeout|timed_out|deadline"
    r"|http_408|http_504|408|504)(?:$|[^a-z0-9])"
)
_TIMEOUT_MSG_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:timed?\s+out|timeout|timed_out|deadline)(?:$|[^a-z0-9])"
    r"|\b(?:http(?:/[0-9.]+)?[\s_]+|status(?:[\s_]code)?[\s:=]+)(?:408|504)\b"
)
_RATE_CODE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:rate|quota|too[\s_]+many[\s_]+requests"
    r"|resource[\s_]?exhausted|http_429|429)(?:$|[^a-z0-9])"
)
_RATE_MSG_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:rate[\s_]?limit|quota|too[\s_]+many[\s_]+requests"
    r"|resource[\s_]?exhausted)(?:$|[^a-z0-9])"
    r"|\b(?:http(?:/[0-9.]+)?[\s_]+|status(?:[\s_]code)?[\s:=]+)429\b"
)
_AUTH_CODE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:auth|authentication|authorization|unauthenticated|unauthorized"
    r"|permission[\s_]?denied|forbidden|access[\s_]+denied"
    r"|http_401|http_403|401|403)(?:$|[^a-z0-9])"
)
_AUTH_MSG_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:authentication|authorization|unauthenticated|unauthorized"
    r"|permission[\s_]?denied|forbidden|access[\s_]+denied)(?:$|[^a-z0-9])"
    r"|\b(?:http(?:/[0-9.]+)?[\s_]+|status(?:[\s_]code)?[\s:=]+)(?:401|403)\b"
)
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z])([A-Z][a-z])")
_CANCEL_CODE_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:(?:operation|task|request|context|execution|run|user|client)[\s_]+)?"
    r"(?:cancel(?:led|ed)(?:[\s_]+(?:error|exception))?|keyboard[\s_]+interrupt"
    r"|interrupted[\s_]+(?:error|exception)|client[\s_]+closed[\s_]+request|http_499)"
    r"(?:$|[^a-z0-9])"
)
_CANCEL_MSG_RE = re.compile(
    r"^\s*(?:cancel(?:led|ed)|interrupted)\s*$"
    r"|(?:^|[^a-z0-9])(?:(?:context|operation|request|task|execution|run|user|stream|call"
    r"|generation)[\s_]+cancel(?:led|ed)|cancel(?:led|ed)[\s_]+by[\s_]+(?:user|client|caller)"
    r"|keyboard[\s_]+interrupt|user[\s_]+interrupt(?:ed)?)(?:$|[^a-z0-9])"
)


def extract_http_status_code(attrs: Mapping[str, Any]) -> int | None:
    """Extracts an integer HTTP status code from OTel HTTP semantic attributes.

    Returns:
        The HTTP status code integer, or `None` if no valid code is present.
    """
    return attr_int(attrs, ("http.response.status_code", "http.status_code"))


def extract_grpc_status_code(attrs: Mapping[str, Any]) -> str | None:
    """Extracts a canonical non-OK gRPC status name (`CANCELLED`..`UNAUTHENTICATED`), or None."""
    for key in ("rpc.grpc.status_code", "grpc.status_code"):
        val = attr_get(attrs, key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            return _GRPC_BY_NUM.get(val)
        if isinstance(val, float) and val.is_integer():
            return _GRPC_BY_NUM.get(int(val))
        if isinstance(val, str):
            raw = val.strip()
            if not raw:
                continue
            try:
                num = float(raw)
                if num.is_integer():
                    return _GRPC_BY_NUM.get(int(num))
            except ValueError:
                pass
            up = raw.upper().removeprefix("GRPC_STATUS_")
            if up in _GRPC_NAME_SET:
                return up
    return None


def is_error_finish_reason(finish_reason: Any) -> bool:
    """Returns True when a provider finish reason denotes an error termination."""
    if finish_reason is None:
        return False
    return str(finish_reason).strip().upper() in ERROR_FINISH_REASONS


def is_explicit_ok_status(status_code: Any) -> bool:
    """Returns True when `status_code` explicitly reports `OK` (`1` / `STATUS_CODE_OK`)."""
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        return status_code == 1
    if isinstance(status_code, str):
        su = status_code.strip().upper().removeprefix("STATUS_CODE_")
        return su in ("1", "OK")
    return False


def is_span_error(
    status_code: Any,
    attrs: Mapping[str, Any],
    *,
    finish_reason: Any = None,
) -> bool:
    """Returns True when span status, HTTP/gRPC code, error attrs, or finish reason errored."""
    if isinstance(status_code, int) and not isinstance(status_code, bool) and status_code == 2:
        return True
    if isinstance(status_code, str):
        su = status_code.strip().upper()
        if su == "2" or "ERROR" in su:
            return True
    if attr_str(attrs, ("error.type", "exception.type")):
        return True
    if not is_explicit_ok_status(status_code):
        http_code = extract_http_status_code(attrs)
        if http_code is not None and http_code >= 400:
            return True
        if extract_grpc_status_code(attrs) is not None:
            return True
    return is_error_finish_reason(finish_reason)


def concrete_error_message(msg: str | None) -> str | None:
    """Returns stripped `msg` unless it is empty or a generic sentinel like `'Error'`."""
    if not msg:
        return None
    stripped = msg.strip()
    if stripped.upper() in _GENERIC_SENTINEL_MESSAGES:
        return None
    return stripped


def extract_span_exception(sp: OtelSpan) -> tuple[str | None, str | None]:
    """Returns `(exception_type, exception_message)` from `sp.events`, preferring concrete text."""
    best: tuple[int, str | None, str | None] | None = None
    for ev in sp.events:
        if str(ev.get("name") or "").strip().lower() != "exception":
            continue
        raw_attrs = ev.get("attributes")
        if not isinstance(raw_attrs, Mapping):
            continue
        etype = attr_str(raw_attrs, ("exception.type",))
        emsg = attr_str(raw_attrs, ("exception.message",))
        if etype is None and emsg is None:
            continue
        rank = 0 if concrete_error_message(emsg) is not None else 1
        if best is None or rank < best[0]:
            best = (rank, etype, emsg)
            if rank == 0:
                break
    return (best[1], best[2]) if best is not None else (None, None)


def _log_severity_priority(rec: ParsedOtelLogRecord) -> int | None:
    sev_txt = rec.severity_text.strip().upper()
    for label, prio in _LOG_SEVERITY_RANK.items():
        if sev_txt == label or sev_txt.startswith(label):
            return prio
    sev_num = rec.severity_number
    parsed_num: int | None = None
    if isinstance(sev_num, int) and not isinstance(sev_num, bool):
        parsed_num = sev_num
    elif isinstance(sev_num, str):
        raw = sev_num.strip().upper()
        if raw.isdigit():
            parsed_num = int(raw)
        else:
            norm = raw.removeprefix("SEVERITY_NUMBER_")
            for label, prio in _LOG_SEVERITY_RANK.items():
                if norm == label or norm.startswith(label):
                    return prio
    if parsed_num is not None:
        if parsed_num >= 21:
            return 0
        if parsed_num >= 17:
            return 3
    return None


def _extract_mapping_error_msg(mapping: Mapping[str, Any]) -> str | None:
    nested_err = mapping.get("error")
    nested_msg = (
        attr_str(nested_err, ("message",))
        if isinstance(nested_err, Mapping)
        else (
            str(nested_err).strip() if isinstance(nested_err, str) and nested_err.strip() else None
        )
    )
    return attr_str(mapping, ("message", "exception.message", "error.message")) or nested_msg


def _extract_single_log_error(rec: ParsedOtelLogRecord) -> str | None:
    ev_name = log_event_name(rec)
    if ev_name and ev_name.lower() in _GENAI_CONTENT_LOG_EVENTS:
        return None
    body = rec.body
    if isinstance(body, str) and body.strip():
        body_map = extract_details_payload(body)
        if body_map:
            found = _extract_mapping_error_msg(body_map)
            if found:
                return found
        return body.strip()
    if isinstance(body, Mapping):
        found = _extract_mapping_error_msg(body)
        if found:
            return found
    return attr_str(rec.attrs, ("exception.message", "error.message"))


def extract_log_error_message(logs: Sequence[ParsedOtelLogRecord]) -> str | None:
    """Returns the highest-severity correlated error log message, or `None` if absent.

    Considers `ERROR`, `CRITICAL`, `ALERT`, `FATAL`, and `EMERGENCY` records.
    """
    best_key: tuple[int, int, int, int] | None = None
    best_msg: str | None = None
    for rec in logs:
        prio = _log_severity_priority(rec)
        if prio is None:
            continue
        msg = _extract_single_log_error(rec)
        if not msg:
            continue
        concrete_rank = 0 if concrete_error_message(msg) is not None else 1
        key = (concrete_rank, prio, rec.time_ns, rec.index)
        if best_key is None or key < best_key:
            best_key = key
            best_msg = msg
    return best_msg


def _split_camel(text: str) -> str:
    return _CAMEL_BOUNDARY_RE.sub(
        lambda m: f"{m.group(1) or m.group(3)}_{m.group(2) or m.group(4)}", text[:4096]
    ).lower()


def infer_error_category(
    *,
    code: str | None = None,
    message: str = "",
    default: str = "error",
) -> str:
    """Derives a coarse error category from an OTel error code or message."""
    code_l = _split_camel(code or "")
    msg_l = _split_camel(message or "")
    if _TIMEOUT_CODE_RE.search(code_l) or _TIMEOUT_MSG_RE.search(msg_l):
        return "timeout"
    if _RATE_CODE_RE.search(code_l) or _RATE_MSG_RE.search(msg_l):
        return "rate_limit"
    if _AUTH_CODE_RE.search(code_l) or _AUTH_MSG_RE.search(msg_l) or "auth" in code_l:
        return "auth"
    if _CANCEL_CODE_RE.search(code_l) or _CANCEL_MSG_RE.search(msg_l):
        return "cancelled"
    return default

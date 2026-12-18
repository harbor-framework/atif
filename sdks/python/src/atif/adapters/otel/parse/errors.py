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

"""Structured ATIF v2.0 `ErrorInfo` aggregation and ranked message precedence for OTel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .error_codes import (
    ERROR_FINISH_REASONS,
    concrete_error_message,
    extract_grpc_status_code,
    extract_http_status_code,
    extract_log_error_message,
    extract_span_exception,
    infer_error_category,
    is_error_finish_reason,
    is_explicit_ok_status,
    is_span_error,
)
from .reasoning import OTEL_EXT_NS
from .salvage import attr_str
from .span_model import OtelSpan, ParsedOtelLogRecord

__all__ = [
    "ERROR_FINISH_REASONS",
    "DescendantError",
    "build_error_info",
    "concrete_error_message",
    "error_info_category",
    "extract_grpc_status_code",
    "extract_http_status_code",
    "extract_log_error_message",
    "extract_span_error_info",
    "extract_span_exception",
    "infer_error_category",
    "is_error_finish_reason",
    "is_explicit_ok_status",
    "is_span_error",
    "should_clear_cancelled_error",
]


@dataclass(frozen=True)
class DescendantError:
    """Best-ranked error diagnostic lifted from a non-LLM/non-tool descendant span.

    Attributes:
        span_id: Span ID of the failing descendant span.
        span_name: Name of the failing descendant span.
        exc_type: Exception type from span exception events, if present.
        exc_message: Exception or error message attribute from the descendant span.
        status_message: Trimmed OTel span status message, if non-empty.
        error_type: Explicit `error.type` / `exception.type` attribute or `exc_type`.
        http_code: HTTP status code from semantic attributes, if present.
        grpc_code: Canonical non-OK gRPC status name, if present.
    """

    span_id: str
    span_name: str
    exc_type: str | None = None
    exc_message: str | None = None
    status_message: str | None = None
    error_type: str | None = None
    http_code: int | None = None
    grpc_code: str | None = None


def build_error_info(
    message: str,
    *,
    code: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Constructs a Dec 5 ATIF v2.0 structured `ErrorInfo` dict."""
    err_obj: dict[str, Any] = {"message": message}
    if code and str(code).strip():
        err_obj["code"] = str(code).strip()
    if category and category.strip():
        err_obj["extensions"] = {OTEL_EXT_NS: {"category": category.strip()}}
    return err_obj


def _error_code_from_attrs(attrs: Mapping[str, Any], exc_type: str | None) -> str | None:
    direct = attr_str(attrs, ("error.type", "exception.type")) or exc_type
    if direct:
        return direct
    http_code = extract_http_status_code(attrs)
    if http_code is not None and http_code >= 400:
        return f"HTTP_{http_code}"
    return extract_grpc_status_code(attrs)


def _child_diagnostics(
    child_spans: Sequence[OtelSpan],
) -> tuple[bool, str | None, str | None, str | None]:
    has_err = False
    exc_type: str | None = None
    exc_msg: str | None = None
    status_msg: str | None = None
    for csp in child_spans:
        c_etype, c_emsg = extract_span_exception(csp)
        c_errored = (
            is_span_error(csp.status_code, csp.attrs) or c_etype is not None or c_emsg is not None
        )
        if not c_errored:
            continue
        has_err = True
        c_attr_msg = attr_str(csp.attrs, ("exception.message", "error.message"))
        if exc_type is None:
            exc_type = _error_code_from_attrs(csp.attrs, c_etype)
        for cand in (c_emsg, c_attr_msg):
            if cand and (exc_msg is None or concrete_error_message(exc_msg) is None):
                exc_msg = cand
        if (
            not is_explicit_ok_status(csp.status_code)
            and csp.status_message.strip()
            and (status_msg is None or concrete_error_message(status_msg) is None)
        ):
            status_msg = csp.status_message.strip()
    return has_err, exc_type, exc_msg, status_msg


def _pick_error_message(candidates: Sequence[str | None], default_message: str) -> str:
    for cand in candidates:
        conc = concrete_error_message(cand)
        if conc is not None:
            return conc
    for cand in candidates:
        if cand and cand.strip():
            return cand.strip()
    return default_message


def extract_span_error_info(
    sp: OtelSpan,
    *,
    eff_attrs: Mapping[str, Any] | None = None,
    finish_reason: Any = None,
    child_spans: Sequence[OtelSpan] = (),
    descendant_error: DescendantError | None = None,
    extra_logs: Sequence[ParsedOtelLogRecord] = (),
    default_message: str = "Span failed",
    default_category: str = "span_error",
) -> dict[str, Any] | None:
    """Extracts a ranked ATIF v2.0 `ErrorInfo` from span, child, descendant, and log signals.

    Returns:
        Structured ATIF v2.0 `ErrorInfo` dict, or `None` when no error signals
        are detected on the span or its correlated children/descendants/logs.
    """
    attrs = eff_attrs if eff_attrs is not None else sp.attrs
    self_etype, self_emsg = extract_span_exception(sp)
    child_err, child_code, child_emsg, child_status = _child_diagnostics(child_spans)
    all_logs = (*sp.logs, *(rec for c in child_spans for rec in c.logs), *extra_logs)
    log_msg = extract_log_error_message(all_logs)
    explicit_ok = is_explicit_ok_status(sp.status_code)
    errored = (
        is_span_error(sp.status_code, attrs, finish_reason=finish_reason)
        or self_etype is not None
        or self_emsg is not None
        or child_err
        or (not explicit_ok and (descendant_error is not None or log_msg is not None))
    )
    if not errored:
        return None

    desc_code: str | None = None
    if descendant_error is not None:
        desc_code = (
            descendant_error.error_type
            or descendant_error.exc_type
            or (
                f"HTTP_{descendant_error.http_code}"
                if descendant_error.http_code is not None and descendant_error.http_code >= 400
                else None
            )
            or descendant_error.grpc_code
        )
    err_code = (
        _error_code_from_attrs(attrs, self_etype)
        or child_code
        or desc_code
        or (str(finish_reason).strip().upper() if is_error_finish_reason(finish_reason) else None)
    )
    candidates: tuple[str | None, ...] = (
        self_emsg,
        attr_str(attrs, ("exception.message", "error.message")),
        child_emsg,
        descendant_error.exc_message if descendant_error is not None else None,
        descendant_error.status_message if descendant_error is not None else None,
        sp.status_message.strip() if (sp.status_message and not explicit_ok) else None,
        child_status,
        log_msg,
        err_code,
    )
    err_msg = _pick_error_message(candidates, default_message)
    cat = infer_error_category(code=err_code, message=err_msg, default=default_category)
    return build_error_info(err_msg, code=err_code, category=cat)


def error_info_category(err_info: Mapping[str, Any] | None) -> str | None:
    """Returns the OTel error category stored in `ErrorInfo.extensions`, if any."""
    if not err_info:
        return None
    exts = err_info.get("extensions")
    if isinstance(exts, Mapping):
        otel_ext = exts.get(OTEL_EXT_NS)
        if isinstance(otel_ext, Mapping):
            cat = otel_ext.get("category")
            if isinstance(cat, str) and cat.strip():
                return cat.strip().lower()
    return None


def _has_non_cancellation_signal(sp: OtelSpan, attrs: Mapping[str, Any]) -> bool:
    http_code = extract_http_status_code(attrs)
    if http_code is not None and http_code >= 400 and http_code != 499:
        return True
    grpc_code = extract_grpc_status_code(attrs)
    if grpc_code is not None and grpc_code != "CANCELLED":
        return True
    self_etype, _ = extract_span_exception(sp)
    explicit_type = attr_str(attrs, ("error.type", "exception.type")) or self_etype
    return bool(explicit_type and infer_error_category(code=explicit_type) != "cancelled")


def should_clear_cancelled_error(
    sp: OtelSpan,
    eff_attrs: Mapping[str, Any],
    child_spans: Sequence[OtelSpan] = (),
) -> bool:
    """Returns True when cancellation is the sole error signal on the span and its children."""
    if _has_non_cancellation_signal(sp, eff_attrs):
        return False
    return not any(_has_non_cancellation_signal(csp, csp.attrs) for csp in child_spans)

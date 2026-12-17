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

"""Implicit/explicit reasoning promotion and multimodal inline-blob hygiene for OTel."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import sha256_urn_for_bytes
from atif.adapters._common.normalize import data_uri_mime as _common_data_uri_mime

from .salvage import attr_str

# Provisional Harbor-owned namespace for OTel-to-ATIF adapter metadata (both trace
# correlation and adapter diagnostics). Do not emit `io.opentelemetry.*` unless
# formally adopted and owned by the OpenTelemetry GenAI SIG; separating minimal
# correlation fields from diagnostics is tracked for a follow-up RFC.
OTEL_EXT_NS = "com.harborframework.otel"
OTEL_EVAL_EXT_NS = "com.harborframework.otel.evaluations"

# Inline base64 payloads up to 64 KiB travel as `data:` URIs; larger payloads are
# stripped to content-addressed `MediaSource` digests + sizes so traces stay compact.
MAX_INLINE_MEDIA_CHARS = 64 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_EXPLICIT_BOLD_THOUGHT_HEADINGS = frozenset(
    {
        "thinking",
        "thinking process",
        "thought process",
        "internal monologue",
    }
)
_EXPLICIT_PLAIN_THOUGHT_PREFIXES: tuple[str, ...] = (
    "thinking process:",
    "thought process:",
    "thought:",
    "internal monologue:",
)
_TOOL_MONOLOGUE_OPENERS: tuple[str, ...] = (
    "Let's ",
    "I need to ",
    "I should ",
    "First, I will ",
    "First, let's ",
    "Let me check ",
    "Let me look ",
    "Hmm, ",
    "We need to ",
)
_ADK_GEMINI_HINTS: tuple[str, ...] = ("google", "gemini", "vertex", "adk")
_NEUTRAL_PROVIDERS = frozenset({"langchain", "langgraph", "traceloop", "openinference"})
_NON_ADK_SCOPE_HINTS: tuple[str, ...] = (
    "openai",
    "anthropic",
    "bedrock",
    "cohere",
    "mistral",
    "vercel",
)


def allows_implicit_adk_reasoning(attrs: Mapping[str, Any], scope_name: str = "") -> bool:
    """Returns True unless `attrs` or `scope_name` identifies a non-ADK/non-Gemini source."""
    provider = (
        attr_str(
            attrs,
            ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "ai.model.provider"),
        )
        or ""
    ).lower()
    model = (
        attr_str(
            attrs,
            ("gen_ai.response.model", "gen_ai.request.model", "llm.model_name", "ai.model.id"),
        )
        or ""
    ).lower()
    if model and not any(h in model for h in _ADK_GEMINI_HINTS):
        return False
    if any(h in model for h in _ADK_GEMINI_HINTS) or any(h in provider for h in _ADK_GEMINI_HINTS):
        return True
    if provider and provider not in _NEUTRAL_PROVIDERS:
        return False
    scope_l = scope_name.strip().lower()
    return not (scope_l and any(h in scope_l for h in _NON_ADK_SCOPE_HINTS))


def _strip_bold_heading(line: str) -> str | None:
    trimmed = line.rstrip()
    without_colon = trimmed[:-1].rstrip() if trimmed.endswith(":") else trimmed
    if not (without_colon.startswith("**") and without_colon.endswith("**")):
        return None
    inner = without_colon[2:-2].strip()
    if inner.endswith(":"):
        inner = inner[:-1].strip()
    if not inner or "*" in inner:
        return None
    return inner


def is_implicit_adk_thought(
    text: str,
    *,
    has_multiple_parts: bool,
    has_tool_call: bool,
) -> bool:
    """Detects ADK/Gemini thought summaries serialized as plain `type: 'text'` blocks."""
    trimmed = text.strip()
    if not trimmed:
        return False
    if "\n" in trimmed:
        first_line, rest = trimmed.split("\n", 1)
        first_line = first_line.rstrip()
        has_body = bool(rest.strip())
    else:
        first_line = trimmed
        has_body = False

    bold_heading = _strip_bold_heading(first_line)
    if bold_heading is not None:
        if bold_heading.lower() in _EXPLICIT_BOLD_THOUGHT_HEADINGS:
            return True
        if has_multiple_parts and has_body:
            return True

    first_lower = first_line.lower()
    if any(first_lower.startswith(pfx) for pfx in _EXPLICIT_PLAIN_THOUGHT_PREFIXES):
        return True
    if has_body and first_lower.rstrip(":").strip() in (
        "thinking process",
        "thought process",
        "internal monologue",
    ):
        return True
    return has_tool_call and any(trimmed.startswith(pfx) for pfx in _TOOL_MONOLOGUE_OPENERS)


def promote_implicit_reasoning(
    msg: dict[str, Any],
    *,
    part0_explicit_non_thought: bool = False,
) -> None:
    """Promotes part 0 of an assistant message to native ATIF `reasoning` when implicit."""
    if part0_explicit_non_thought:
        return
    if str(msg.get("role") or "").lower() not in ("assistant", "model", "ai", "agent", "bot"):
        return
    parts: list[dict[str, Any]] = msg.get("parts") or []
    if not parts:
        return
    if any("reasoning" in p or p.get("type") == "reasoning" for p in parts):
        return
    first = parts[0]
    first_text = first.get("text")
    if not isinstance(first_text, str):
        return
    tool_calls = msg.get("tool_calls") or []
    has_tool_call = bool(tool_calls)
    has_multiple_parts = (len(parts) + len(tool_calls)) > 1
    if is_implicit_adk_thought(
        first_text,
        has_multiple_parts=has_multiple_parts,
        has_tool_call=has_tool_call,
    ):
        parts[0] = {"type": "reasoning", "reasoning": {"text": first_text}}


def redacted_reasoning_part() -> dict[str, Any]:
    """Builds a Dec 5 ATIF v2.0 redacted reasoning `ContentPart`."""
    return {
        "type": "reasoning",
        "reasoning": {},
        "extensions": {OTEL_EXT_NS: {"redacted": True}},
    }


def sniff_base64_mime(b64: str) -> str:
    """Infers a MIME type from common base64 magic-byte prefixes."""
    head = b64[:8]
    if head.startswith("iVBOR"):
        return "image/png"
    if head.startswith("/9j/"):
        return "image/jpeg"
    if head.startswith("R0lGOD"):
        return "image/gif"
    if head.startswith("UklGR"):
        return "image/webp"
    if head.startswith("JVBER"):
        return "application/pdf"
    return "application/octet-stream"


def looks_like_base64_media(text: str) -> bool:
    """Returns True for a long whitespace-free base64 string of a known binary format."""
    return (
        len(text) > 256
        and sniff_base64_mime(text) != "application/octet-stream"
        and not any(ch.isspace() for ch in text)
    )


def data_uri_mime(uri: str) -> str | None:
    """Extracts the MIME type from a `data:<mime>;base64,...` URI, or `None`."""
    return _common_data_uri_mime(uri, default="") or None


def _normalize_sha256_digest(digest: str | None) -> str | None:
    if not isinstance(digest, str):
        return None
    s = digest.strip().lower()
    if not s:
        return None
    if s.startswith("urn:sha256:"):
        hex_part = s[len("urn:sha256:") :]
    elif s.startswith("sha256:"):
        hex_part = s[len("sha256:") :]
    else:
        hex_part = s
    return f"urn:sha256:{hex_part}" if _SHA256_HEX_RE.fullmatch(hex_part) else None


def _decode_media_bytes(data: str) -> bytes:
    compact = "".join(data.split())
    if not compact:
        return data.encode("utf-8", errors="replace")
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return data.encode("utf-8", errors="replace")


def _attach_stripped_digest(source: dict[str, Any], raw_bytes: bytes) -> None:
    if "digest" not in source:
        source["digest"] = sha256_urn_for_bytes(raw_bytes)
    source["size_bytes"] = len(raw_bytes)


def build_media_content_part(
    mime_type: str,
    *,
    data: str | None = None,
    uri: str | None = None,
    digest: str | None = None,
) -> dict[str, Any]:
    """Builds a valid ATIF v2.0 media `ContentPart`, stripping >64 KiB inline blobs."""
    if uri is None and data is not None and data.lower().startswith("data:"):
        uri = data
        data = None
    eff_mime = (
        (mime_type or "").strip()
        or (data_uri_mime(uri) if uri else None)
        or (sniff_base64_mime(data) if data else "application/octet-stream")
    )
    kind = "document"
    for prefix in ("image", "audio", "video"):
        if eff_mime.lower().startswith(f"{prefix}/"):
            kind = prefix
            break

    source: dict[str, Any] = {"media_type": eff_mime}
    norm_digest = _normalize_sha256_digest(digest)
    if norm_digest:
        source["digest"] = norm_digest
    if uri:
        if uri.lower().startswith("data:") and len(uri) > MAX_INLINE_MEDIA_CHARS:
            hdr, _, payload = uri.partition(",")
            raw_bytes = (
                _decode_media_bytes(payload)
                if ";base64" in hdr.lower()
                else payload.encode("utf-8", errors="replace")
            )
            _attach_stripped_digest(source, raw_bytes)
        else:
            source["uri"] = uri
    elif data is not None:
        if len(data) <= MAX_INLINE_MEDIA_CHARS:
            source["uri"] = f"data:{eff_mime};base64,{data}"
        else:
            _attach_stripped_digest(source, _decode_media_bytes(data))

    if "uri" not in source and "digest" not in source:
        return {"type": "data", "data": {"media_type": eff_mime}}
    return {"type": kind, "source": source}

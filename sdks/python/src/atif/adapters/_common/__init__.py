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

"""Shared adapter utilities re-exported from common helpers, event builders, and canonicalizers."""

from __future__ import annotations

from atif.adapters._common._helpers import EPOCH_ISO
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.canonical_mcp import clean_mcp_server_name
from atif.adapters._common.events import apply_hints, consolidate_events, make_atif_event
from atif.adapters._common.normalize import (
    attr_first_present,
    data_uri_mime,
    decode_b64_blobs,
    exit_code_canonical,
    is_ascii_digits,
    normalize_token_metrics,
    parse_non_negative_float,
    parse_optional_bool,
    parse_tool_args,
    read_stream_bounded,
)

__all__ = [
    "EPOCH_ISO",
    "apply_hints",
    "attr_first_present",
    "canonicalize_action",
    "clean_mcp_server_name",
    "consolidate_events",
    "data_uri_mime",
    "decode_b64_blobs",
    "exit_code_canonical",
    "is_ascii_digits",
    "make_atif_event",
    "normalize_token_metrics",
    "parse_non_negative_float",
    "parse_optional_bool",
    "parse_tool_args",
    "read_stream_bounded",
]

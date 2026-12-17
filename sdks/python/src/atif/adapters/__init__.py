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

"""Pure-Python harness adapters and session stores for ATIF v2.0.

Adapters split cleanly along two zero-dependency protocols:

- :class:`StreamAdapter`: detects and streams ATIF v2.0 ``EventRecord`` dictionaries
  (``.atif-e.jsonl``) from a single binary stream.
- :class:`SessionStore` / :class:`StoreSession`: discovers :class:`SessionRef` entries
  and streams sessions from multi-session stores (filesystem directories or databases).

Calling :func:`convert`, :func:`convert_bytes`, :func:`convert_session`, or
:func:`consolidate_events` delegates consolidation and hydration lazily to
``atif[pydantic]`` and raises :class:`~atif.errors.MissingExtraError` if absent.

Third-party adapters and stores are discovered via the ``atif.adapters`` and
``atif.session_stores`` package entry-point groups::

    [project.entry-points."atif.adapters"]
    my-agent = "my_pkg.atif_adapter:MyAdapter"

    [project.entry-points."atif.session_stores"]
    my-agent = "my_pkg.atif_adapter:MyStore"
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from atif.adapters.discovery import (
    FilesystemSessionStore,
    dedup_roots,
    existing_locations,
    is_dir_no_symlink,
    make_file_session_ref,
    walk_session_files,
)
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    ENTRY_POINT_GROUP,
    STORE_ENTRY_POINT_GROUP,
    AdapterInfo,
    AdapterSource,
    BytesSource,
    ConvertOptions,
    PathLike,
    SessionRef,
    SessionStore,
    StoreSession,
    StreamAdapter,
    StreamSource,
    has_step_or_action_events,
    normalize_agent_name,
)
from atif.adapters.registry import (
    adapter_meta_extensions,
    consolidate_events,
    convert,
    convert_all,
    convert_bytes,
    convert_session,
    detect_adapter,
    detect_adapter_bytes,
    discover_sessions,
    existing_log_roots,
    find_session_store,
    get_adapter,
    get_session_store,
    iter_events,
    iter_events_bytes,
    list_adapters,
    list_stores,
    reset_registry_cache,
)
from atif.errors import AmbiguousAdapterError

if TYPE_CHECKING:
    from .antigravity import AntigravityAdapter, AntigravityStore
    from .claude_code import ClaudeCodeAdapter, ClaudeCodeStore
    from .codex import CodexAdapter, CodexStore
    from .cursor import CursorAdapter, CursorStore

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AntigravityAdapter": ("antigravity", "AntigravityAdapter"),
    "AntigravityStore": ("antigravity", "AntigravityStore"),
    "ClaudeCodeAdapter": ("claude_code", "ClaudeCodeAdapter"),
    "ClaudeCodeStore": ("claude_code", "ClaudeCodeStore"),
    "CodexAdapter": ("codex", "CodexAdapter"),
    "CodexStore": ("codex", "CodexStore"),
    "CursorAdapter": ("cursor", "CursorAdapter"),
    "CursorStore": ("cursor", "CursorStore"),
}

__all__ = [
    "ADAPTER_EXTENSION_NAMESPACE",
    "ENTRY_POINT_GROUP",
    "STORE_ENTRY_POINT_GROUP",
    "AdapterInfo",
    "AdapterSource",
    "AmbiguousAdapterError",
    "AntigravityAdapter",
    "AntigravityStore",
    "BytesSource",
    "ClaudeCodeAdapter",
    "ClaudeCodeStore",
    "CodexAdapter",
    "CodexStore",
    "ConvertOptions",
    "CursorAdapter",
    "CursorStore",
    "FilesystemSessionStore",
    "PathLike",
    "SessionRef",
    "SessionStore",
    "StoreSession",
    "StreamAdapter",
    "StreamSource",
    "adapter_meta_extensions",
    "consolidate_events",
    "convert",
    "convert_all",
    "convert_bytes",
    "convert_session",
    "dedup_roots",
    "detect_adapter",
    "detect_adapter_bytes",
    "discover_sessions",
    "existing_locations",
    "existing_log_roots",
    "find_session_store",
    "get_adapter",
    "get_session_store",
    "has_step_or_action_events",
    "is_dir_no_symlink",
    "iter_events",
    "iter_events_bytes",
    "list_adapters",
    "list_stores",
    "make_file_session_ref",
    "normalize_agent_name",
    "reset_registry_cache",
    "walk_session_files",
]


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        mod = importlib.import_module(f".{target[0]}", __name__)
        val = getattr(mod, target[1])
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

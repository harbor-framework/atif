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

"""Hub-and-spoke harness adapters for ATIF v2.0.

Every adapter converts to and/or from **ATIF v2.0** and lives in one colocated class
implementing whichever capability protocols it supports:

- :class:`Importer`: converts a finite native harness binary stream into ATIF v2.0 NDJSON
  (``atif-e@2.0`` events or ``atif@2.0`` trajectories).
- :class:`Exporter`: exports an ATIF v2.0 stream into a native harness format.
- :class:`PathImporter` / :class:`PathExporter`: optional ``Path -> Path`` fast paths for
  Rust/PyO3 native file I/O or companion-file/directory harnesses.
- :class:`SessionStore` / :class:`SimpleSessionStore`: discovers local sessions (directories
  or databases) for :func:`open_store`, :func:`discover_sessions`, and ``atif sync``.

Dependency boundary:
    ``iter_events()``, ``iter_events_bytes()``, and ``convert()`` / ``convert_stream()``
    targeting ``atif-e@2.0`` have **zero runtime dependencies**. Default consolidated
    ``to_format="atif@2.0"``, ``load()``, ``load_bytes()``, ``dump()``, ``dump_bytes()``,
    and ``consolidate_events()`` lazily require ``atif[pydantic]`` and raise
    :class:`~atif.errors.MissingExtraError` when absent.

Stateful OTLP ingestion:
    :func:`convert_stream` handles finite streams. For multi-request, out-of-order OTLP
    ``/v1/traces`` + ``/v1/logs`` HTTP receivers, use :mod:`atif.adapters.otel`
    (``OtlpBuffer``, ``OtlpLimits``, and the staged span/log reconstruction helpers).

External packages register a single entry point under ``atif.adapters``::

    [project.entry-points."atif.adapters"]
    my-agent = "my_pkg.adapter:MyAgentAdapter"

Unregistered local/private adapter instances can also be passed directly to ``from_format=``,
``to_format=``, or :func:`open_store`, or registered on an isolated :class:`AdapterRegistry`.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from atif.adapters._common.events import consolidate_events
from atif.adapters.discovery import (
    FilesystemSessionMixin,
    OpenedStore,
    dedup_roots,
    existing_locations,
    is_dir_no_symlink,
    make_file_session_ref,
    walk_session_files,
)
from atif.adapters.formats import (
    ATIF_V1_FORMAT,
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    FormatSpec,
    parse_format_spec,
    version_matches,
)
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    ENTRY_POINT_GROUP,
    Adapter,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    Detectable,
    EventIteratorAdapter,
    Exporter,
    Finding,
    Importer,
    PathExporter,
    PathImporter,
    PathLike,
    SessionRef,
    SessionStore,
    Severity,
    SimpleSessionStore,
    StoreSession,
    get_adapter_info,
    has_step_or_action_events,
    normalize_agent_name,
)
from atif.adapters.registry import (
    AdapterRegistry,
    adapter_meta_extensions,
    convert,
    convert_stream,
    detect_adapter,
    detect_adapter_bytes,
    detect_source,
    detect_source_bytes,
    discover_sessions,
    dump,
    dump_bytes,
    existing_log_roots,
    find_session_store,
    get_adapter,
    get_exporter,
    get_importer,
    get_session_store,
    iter_events,
    iter_events_bytes,
    list_adapters,
    list_stores,
    load,
    load_all,
    load_bytes,
    load_session,
    open_store,
    reset_registry_cache,
)
from atif.adapters.streams import write_event_stream
from atif.errors import AmbiguousAdapterError

if TYPE_CHECKING:
    from .antigravity_cli import AntigravityCliAdapter
    from .claude_code import ClaudeCodeAdapter
    from .codex import CodexAdapter
    from .cursor import CursorAdapter
    from .mini_swe_agent import MiniSweAgentAdapter
    from .otel import OtelAdapter

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AntigravityCliAdapter": ("antigravity_cli", "AntigravityCliAdapter"),
    "ClaudeCodeAdapter": ("claude_code", "ClaudeCodeAdapter"),
    "CodexAdapter": ("codex", "CodexAdapter"),
    "CursorAdapter": ("cursor", "CursorAdapter"),
    "MiniSweAgentAdapter": ("mini_swe_agent", "MiniSweAgentAdapter"),
    "OtelAdapter": ("otel", "OtelAdapter"),
}

__all__ = [
    "ADAPTER_EXTENSION_NAMESPACE",
    "ATIF_V1_FORMAT",
    "ATIF_V2_EVENTS_FORMAT",
    "ATIF_V2_FORMAT",
    "ENTRY_POINT_GROUP",
    "Adapter",
    "AdapterInfo",
    "AdapterRegistry",
    "AmbiguousAdapterError",
    "AntigravityCliAdapter",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "ConvertOptions",
    "ConvertResult",
    "CursorAdapter",
    "Detectable",
    "EventIteratorAdapter",
    "Exporter",
    "FilesystemSessionMixin",
    "Finding",
    "FormatSpec",
    "Importer",
    "MiniSweAgentAdapter",
    "OpenedStore",
    "OtelAdapter",
    "PathExporter",
    "PathImporter",
    "PathLike",
    "SessionRef",
    "SessionStore",
    "Severity",
    "SimpleSessionStore",
    "StoreSession",
    "adapter_meta_extensions",
    "consolidate_events",
    "convert",
    "convert_stream",
    "dedup_roots",
    "detect_adapter",
    "detect_adapter_bytes",
    "detect_source",
    "detect_source_bytes",
    "discover_sessions",
    "dump",
    "dump_bytes",
    "existing_locations",
    "existing_log_roots",
    "find_session_store",
    "get_adapter",
    "get_adapter_info",
    "get_exporter",
    "get_importer",
    "get_session_store",
    "has_step_or_action_events",
    "is_dir_no_symlink",
    "iter_events",
    "iter_events_bytes",
    "list_adapters",
    "list_stores",
    "load",
    "load_all",
    "load_bytes",
    "load_session",
    "make_file_session_ref",
    "normalize_agent_name",
    "open_store",
    "parse_format_spec",
    "reset_registry_cache",
    "version_matches",
    "walk_session_files",
    "write_event_stream",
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

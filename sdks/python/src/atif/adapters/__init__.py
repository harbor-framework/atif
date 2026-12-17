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

"""Pure-Python harness adapters converting native agent logs to ATIF v2.0 events.

Adapters emit streaming ATIF v2.0 ``EventRecord`` dictionaries (``.atif-e.jsonl``)
with zero runtime dependencies beyond the Python standard library. Calling
:func:`convert` delegates consolidation and hydration to ``atif[pydantic]``
lazily and raises :class:`~atif.errors.MissingExtraError` if absent.

Third-party adapters are discovered automatically via the ``atif.adapters``
package entry-point group::

    [project.entry-points."atif.adapters"]
    my-agent = "my_pkg.atif_adapter:MyAdapter"
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from atif._version import __version__
from atif.adapters._common.events import apply_hints
from atif.adapters.discovery import (
    DEFAULT_LOG_ROOTS,
    DiscoveredSession,
    discover_in_roots,
    discover_sessions,
    existing_log_roots,
    normalize_agent_name,
)
from atif.errors import UnsupportedFormatError

if TYPE_CHECKING:
    from atif.v2.documents import AtifTrajectoriesDocument

    from .claude_code import ClaudeCodeAdapter
    from .codex import CodexAdapter

ENTRY_POINT_GROUP = "atif.adapters"
ADAPTER_EXTENSION_NAMESPACE = "com.harborframework.adapter"
RawSource = str | bytes | Mapping[str, Any] | Sequence[Any] | Path

_PATH_SUFFIXES: tuple[str, ...] = (
    ".jsonl",
    ".json",
    ".log",
    ".pb",
    ".bin",
    ".gz",
    ".txt",
    ".atif",
)


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    """Metadata describing a registered harness adapter."""

    name: str
    label: str
    version: str
    log_roots: tuple[str, ...] = ()
    description: str = ""
    source: str = "builtin"


@runtime_checkable
class Adapter(Protocol):
    """Protocol implemented by ATIF v2.0 harness adapters.

    Adapters may also implement an optional
    ``discover(self, roots: Sequence[Path] | None = None) -> list[DiscoveredSession]``
    method used by :func:`discover_sessions`. When omitted, :func:`discover_sessions`
    walks ``info.log_roots`` (or explicit ``roots``) for JSONL session files.
    """

    @property
    def info(self) -> AdapterInfo: ...

    def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
        """Return ``True`` if ``raw_data`` / ``filename`` looks like this harness's log."""
        ...

    def convert(
        self,
        raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
        *,
        session_id: str = "",
        trajectory_id: str = "",
        filename: str = "",
        model: str = "",
        agent_version: str = "",
    ) -> list[dict[str, Any]]:
        """Convert a native harness log into ATIF v2.0 ``EventRecord`` dicts."""
        ...


def adapter_meta_extensions(
    adapter_or_info: Adapter | AdapterInfo | str,
) -> dict[str, dict[str, str]]:
    """Build ``meta.extensions`` provenance recording the adapter name and version."""
    if isinstance(adapter_or_info, str):
        info = get_adapter(adapter_or_info).info
    elif isinstance(adapter_or_info, AdapterInfo):
        info = adapter_or_info
    else:
        info = adapter_or_info.info
    return {
        ADAPTER_EXTENSION_NAMESPACE: {
            "name": info.name,
            "version": info.version,
        }
    }


def _read_source(
    source: RawSource, filename: str
) -> tuple[str | bytes | Mapping[str, Any] | Sequence[Any], str]:
    if isinstance(source, Path):
        return source.read_bytes(), filename or str(source)
    return source, filename


def _is_nonempty_source(raw_data: str | bytes | Mapping[str, Any] | Sequence[Any]) -> bool:
    if isinstance(raw_data, (str, bytes)):
        return bool(raw_data.strip())
    return bool(raw_data)


def _has_step_or_action_events(events: Sequence[Mapping[str, Any]]) -> bool:
    for rec in events:
        if rec.get("type") != "event":
            continue
        ev = rec.get("event")
        if isinstance(ev, Mapping) and ("step" in ev or "action" in ev):
            return True
    return False


def _looks_like_file_path(value: str) -> bool:
    s = value.strip()
    if not s or "\n" in s or "\r" in s or s[0] in "{[":
        return False
    if "/" in s or "\\" in s or s.startswith(("~", "./", "../")):
        return True
    if s.lower().endswith(_PATH_SUFFIXES):
        return True
    try:
        return Path(s).expanduser().exists()
    except OSError:
        return False


def _path_hint(source: RawSource) -> str:
    if isinstance(source, str) and _looks_like_file_path(source):
        return (
            " Strings are treated as raw log content, not file paths; "
            "pass Path(...) to read from disk."
        )
    return ""


def _invoke_callable_adapter(
    fn: Callable[..., Any],
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str,
    trajectory_id: str,
    filename: str,
    model: str,
    agent_version: str,
) -> list[dict[str, Any]]:
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    candidates = {
        "session_id": session_id,
        "trajectory_id": trajectory_id,
        "filename": filename,
        "model": model,
        "agent_version": agent_version,
    }
    kwargs = {k: v for k, v in candidates.items() if accepts_kwargs or k in params}
    result = list(fn(raw_data, **kwargs))
    return apply_hints(result, model=model, agent_version=agent_version)


class _FunctionAdapter:
    """Adapter wrapping a bare ``convert(raw_data, ...)`` callable as an :class:`Adapter`."""

    _applies_hints = True

    def __init__(
        self,
        info: AdapterInfo,
        convert_fn: Callable[..., Any],
        detect_fn: Callable[..., bool] | None = None,
        discover_fn: Callable[[Sequence[Path] | None], list[DiscoveredSession]] | None = None,
    ) -> None:
        self._info = info
        self._convert_fn = convert_fn
        self._detect_fn = detect_fn
        self._discover_fn = discover_fn

    @property
    def info(self) -> AdapterInfo:
        return self._info

    def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
        if self._detect_fn is None:
            return False
        sig = inspect.signature(self._detect_fn)
        if "filename" in sig.parameters:
            return bool(self._detect_fn(raw_data, filename=filename))
        return bool(self._detect_fn(raw_data))

    def convert(
        self,
        raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
        *,
        session_id: str = "",
        trajectory_id: str = "",
        filename: str = "",
        model: str = "",
        agent_version: str = "",
    ) -> list[dict[str, Any]]:
        return _invoke_callable_adapter(
            self._convert_fn,
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=filename,
            model=model,
            agent_version=agent_version,
        )

    def discover(self, roots: Sequence[Path] | None = None) -> list[DiscoveredSession]:
        if self._discover_fn is not None:
            return list(self._discover_fn(roots))
        return discover_in_roots(self._info.name, roots, self._info.log_roots)


class _PluginAdapterProxy:
    """Wraps a third-party :class:`Adapter` so its ``info.source`` reports ``"plugin"``."""

    def __init__(self, inner: Adapter, info: AdapterInfo) -> None:
        self._inner = inner
        self._info = info

    @property
    def info(self) -> AdapterInfo:
        return self._info

    def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
        return self._inner.detect(raw_data, filename=filename)

    def convert(
        self,
        raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
        *,
        session_id: str = "",
        trajectory_id: str = "",
        filename: str = "",
        model: str = "",
        agent_version: str = "",
    ) -> list[dict[str, Any]]:
        return self._inner.convert(
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=filename,
            model=model,
            agent_version=agent_version,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _builtin_meta() -> dict[str, AdapterInfo]:
    return {
        "claude-code": AdapterInfo(
            name="claude-code",
            label="Claude Code",
            version=__version__,
            log_roots=DEFAULT_LOG_ROOTS["claude-code"],
            description="Claude Code JSONL session transcripts.",
            source="builtin",
        ),
        "codex": AdapterInfo(
            name="codex",
            label="Codex CLI",
            version=__version__,
            log_roots=DEFAULT_LOG_ROOTS["codex"],
            description="OpenAI Codex CLI rollout and transcript logs.",
            source="builtin",
        ),
    }


def _load_claude_code_adapter() -> Adapter:
    from .claude_code import ClaudeCodeAdapter

    return ClaudeCodeAdapter()


def _load_codex_adapter() -> Adapter:
    from .codex import CodexAdapter

    return CodexAdapter()


_BUILTIN_LOADERS: dict[str, Callable[[], Adapter]] = {
    "claude-code": _load_claude_code_adapter,
    "codex": _load_codex_adapter,
}


def _is_builtin_ep_value(ep_value: str) -> bool:
    return ep_value == "atif.adapters" or ep_value.startswith(("atif.adapters.", "atif.adapters:"))


def _coerce_entry_point_adapter(
    name: str,
    loaded: Any,
    ep_value: str,
    *,
    version: str = "0.0.0",
    is_builtin: bool = False,
) -> Adapter:
    if isinstance(loaded, type):
        loaded = loaded()
    if isinstance(loaded, Adapter):
        if not is_builtin and loaded.info.source != "plugin":
            return _PluginAdapterProxy(loaded, replace(loaded.info, source="plugin"))
        return loaded
    if callable(loaded):
        key = normalize_agent_name(name)
        builtin_loader = _BUILTIN_LOADERS.get(key)
        builtin_adapter = builtin_loader() if builtin_loader is not None else None
        builtin_info = builtin_adapter.info if builtin_adapter is not None else None
        return _FunctionAdapter(
            info=AdapterInfo(
                name=key,
                label=builtin_info.label if builtin_info is not None else name,
                version=version,
                log_roots=builtin_info.log_roots if builtin_info is not None else (),
                description=f"Plugin adapter loaded from {ep_value}",
                source="plugin",
            ),
            convert_fn=loaded,
            detect_fn=builtin_adapter.detect if builtin_adapter is not None else None,
            discover_fn=(
                getattr(builtin_adapter, "discover", None) if builtin_adapter is not None else None
            ),
        )
    raise TypeError(
        f"Entry point {name!r} ({ep_value}) in group {ENTRY_POINT_GROUP!r} "
        f"must resolve to an Adapter or callable, got {type(loaded).__name__}."
    )


def _iter_entry_points() -> Sequence[metadata.EntryPoint]:
    return tuple(metadata.entry_points(group=ENTRY_POINT_GROUP))


def _ep_version(ep: metadata.EntryPoint) -> str:
    return str(getattr(getattr(ep, "dist", None), "version", None) or "0.0.0")


def list_adapters() -> list[AdapterInfo]:
    """Return metadata for all built-in and installed plugin adapters."""
    found: dict[str, AdapterInfo] = _builtin_meta()
    for ep in _iter_entry_points():
        key = normalize_agent_name(ep.name)
        is_builtin = _is_builtin_ep_value(ep.value)
        if key in found and is_builtin:
            continue
        try:
            adapter = _coerce_entry_point_adapter(
                ep.name,
                ep.load(),
                ep.value,
                version=_ep_version(ep),
                is_builtin=is_builtin,
            )
            info = adapter.info
        except Exception:
            info = AdapterInfo(
                name=key,
                label=ep.name,
                version=_ep_version(ep),
                description=f"Plugin adapter ({ep.value})",
                source="plugin",
            )
        found[key] = info
    return [found[k] for k in sorted(found)]


def get_adapter(name: str) -> Adapter:
    """Resolve an adapter by harness name (built-in or ``atif.adapters`` entry point)."""
    key = normalize_agent_name(name)
    for ep in _iter_entry_points():
        if normalize_agent_name(ep.name) == key and not _is_builtin_ep_value(ep.value):
            return _coerce_entry_point_adapter(
                ep.name, ep.load(), ep.value, version=_ep_version(ep), is_builtin=False
            )
    loader = _BUILTIN_LOADERS.get(key)
    if loader is not None:
        return loader()
    for ep in _iter_entry_points():
        if normalize_agent_name(ep.name) == key:
            return _coerce_entry_point_adapter(
                ep.name,
                ep.load(),
                ep.value,
                version=_ep_version(ep),
                is_builtin=_is_builtin_ep_value(ep.value),
            )
    available = ", ".join(a.name for a in list_adapters())
    raise UnsupportedFormatError(f"Unknown adapter {name!r}. Available adapters: {available}")


_DETECT_PREFIX_BYTES = 65_536
_DETECT_MAX_BYTES = 16 * 1024 * 1024


def _read_detect_sample(path: Path) -> bytes:
    """Read a full JSON file or newline-aligned JSONL prefix up to ``_DETECT_MAX_BYTES``."""
    with path.open("rb") as fh:
        if path.suffix.lower() != ".jsonl":
            try:
                size = path.stat().st_size
            except OSError:
                size = _DETECT_MAX_BYTES + 1
            if size <= _DETECT_MAX_BYTES:
                return fh.read(_DETECT_MAX_BYTES)
        chunk = fh.read(_DETECT_PREFIX_BYTES)
        if len(chunk) == _DETECT_PREFIX_BYTES and not chunk.endswith(b"\n"):
            chunk += fh.readline(_DETECT_MAX_BYTES - len(chunk))
        return chunk


def detect_adapter(sample: str | bytes | Path, *, filename: str = "") -> str | None:
    """Return the first registered adapter name that recognizes ``sample``, or ``None``."""
    raw = _read_detect_sample(sample) if isinstance(sample, Path) else sample
    eff_name = filename or (str(sample) if isinstance(sample, Path) else "")
    for info in list_adapters():
        try:
            adapter = get_adapter(info.name)
            if adapter.detect(raw, filename=eff_name):
                return info.name
        except Exception:
            continue
    return None


def _convert_to_events_with_adapter(
    source: RawSource,
    *,
    agent: str | None = None,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    model: str = "",
    agent_version: str = "",
) -> tuple[Adapter, list[dict[str, Any]]]:
    eff_name = filename or (str(source) if isinstance(source, Path) else "")
    resolved_agent = agent
    if not resolved_agent:
        if isinstance(source, (str, bytes, Path)):
            resolved_agent = detect_adapter(source, filename=eff_name)
        if not resolved_agent:
            raise UnsupportedFormatError(
                "Could not auto-detect agent harness format; pass agent=<name> explicitly."
                f"{_path_hint(source)}"
            )
    raw_data, eff_name = _read_source(source, filename)
    adapter = get_adapter(resolved_agent)
    events = list(
        adapter.convert(
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=eff_name,
            model=model,
            agent_version=agent_version,
        )
    )
    if not getattr(adapter, "_applies_hints", False):
        events = apply_hints(events, model=model, agent_version=agent_version)
    if _is_nonempty_source(raw_data) and not _has_step_or_action_events(events):
        raise UnsupportedFormatError(
            f"Adapter {adapter.info.name!r} produced no step or action events from non-empty "
            f"input.{_path_hint(source)}"
        )
    return adapter, events


def convert_to_events(
    source: RawSource,
    *,
    agent: str | None = None,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    model: str = "",
    agent_version: str = "",
) -> list[dict[str, Any]]:
    """Convert a native agent log into ATIF v2.0 ``EventRecord`` dicts (zero-dep)."""
    _, events = _convert_to_events_with_adapter(
        source,
        agent=agent,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        model=model,
        agent_version=agent_version,
    )
    return events


def convert(
    source: RawSource,
    *,
    agent: str | None = None,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    model: str = "",
    agent_version: str = "",
    self_contained: bool = False,
) -> AtifTrajectoriesDocument:
    """Convert a native agent log into a consolidated, hydrated ``AtifTrajectoriesDocument``.

    Requires ``atif[pydantic]``; raises :class:`~atif.errors.MissingExtraError` otherwise.
    """
    from atif.adapters._common.events import consolidate_events

    adapter, events = _convert_to_events_with_adapter(
        source,
        agent=agent,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        model=model,
        agent_version=agent_version,
    )
    return consolidate_events(
        events,
        bundle=True,
        self_contained=self_contained,
        meta_extensions=adapter_meta_extensions(adapter),
    )


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ClaudeCodeAdapter": ("claude_code", "ClaudeCodeAdapter"),
    "CodexAdapter": ("codex", "CodexAdapter"),
}

__all__ = [
    "ADAPTER_EXTENSION_NAMESPACE",
    "DEFAULT_LOG_ROOTS",
    "ENTRY_POINT_GROUP",
    "Adapter",
    "AdapterInfo",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "DiscoveredSession",
    "adapter_meta_extensions",
    "convert",
    "convert_to_events",
    "detect_adapter",
    "discover_sessions",
    "existing_log_roots",
    "get_adapter",
    "list_adapters",
    "normalize_agent_name",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        mod = importlib.import_module(f".{target[0]}", __name__)
        val = getattr(mod, target[1])
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

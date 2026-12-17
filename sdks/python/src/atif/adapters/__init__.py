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

"""Pure-Python harness mappers converting native agent logs to ATIF v2.0 events.

Mappers emit streaming ATIF v2.0 ``EventRecord`` dictionaries (``.atif-e.jsonl``)
with zero runtime dependencies beyond the Python standard library. Calling
:func:`convert` delegates consolidation and hydration to ``atif[pydantic]``
lazily and raises :class:`~atif.errors.MissingExtraError` if absent.

Third-party mappers are discovered automatically via the ``atif.mappers``
package entry-point group::

    [project.entry-points."atif.mappers"]
    my-agent = "my_pkg.atif_mapper:convert"
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from atif._version import __version__
from atif.adapters.discovery import (
    DEFAULT_LOG_ROOTS,
    DiscoveredSession,
    discover_sessions,
    existing_log_roots,
    normalize_agent_name,
)
from atif.errors import UnsupportedFormatError

if TYPE_CHECKING:
    from .claude_code import (
        ClaudeCodeTranslator,
        looks_like_claude_code,
        translate_claude_code_to_atif_events,
    )
    from .codex import (
        CodexTranslator,
        looks_like_codex,
        translate_codex_to_atif_events,
    )

ENTRY_POINT_GROUP = "atif.mappers"
RawSource = str | bytes | Mapping[str, Any] | Sequence[Any] | Path


@dataclass(frozen=True, slots=True)
class MapperInfo:
    """Metadata describing a registered harness mapper."""

    name: str
    label: str
    version: str
    log_roots: tuple[str, ...] = ()
    description: str = ""
    source: str = "builtin"


@runtime_checkable
class Mapper(Protocol):
    """Protocol implemented by ATIF v2.0 harness mappers."""

    @property
    def info(self) -> MapperInfo: ...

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


def _apply_hints(
    events: list[dict[str, Any]],
    *,
    model: str = "",
    agent_version: str = "",
) -> list[dict[str, Any]]:
    if not model and not agent_version:
        return events
    for idx, rec in enumerate(events):
        if rec.get("type") != "event":
            continue
        ev = rec.get("event")
        if not isinstance(ev, Mapping):
            continue
        traj = ev.get("trajectory")
        if not isinstance(traj, Mapping):
            continue
        agent = traj.get("agent")
        if not isinstance(agent, Mapping):
            continue
        new_agent = dict(agent)
        changed = False
        if agent_version and not new_agent.get("version"):
            new_agent["version"] = agent_version
            changed = True
        if model and not new_agent.get("model"):
            new_agent["model"] = {"name": model}
            changed = True
        elif (
            model
            and isinstance(new_agent.get("model"), Mapping)
            and not new_agent["model"].get("name")
        ):
            new_agent["model"] = {**new_agent["model"], "name": model}
            changed = True
        if changed:
            out = list(events)
            out[idx] = {**rec, "event": {**ev, "trajectory": {**traj, "agent": new_agent}}}
            return out
        break
    return events


def _read_source(
    source: RawSource, filename: str
) -> tuple[str | bytes | Mapping[str, Any] | Sequence[Any], str]:
    if isinstance(source, Path):
        return source.read_bytes(), filename or str(source)
    return source, filename


def _invoke_callable_mapper(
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
    return _apply_hints(result, model=model, agent_version=agent_version)


class _FunctionMapper:
    """Adapter wrapping a bare ``convert(raw_data, ...)`` callable as a :class:`Mapper`."""

    def __init__(
        self,
        info: MapperInfo,
        convert_fn: Callable[..., Any],
        detect_fn: Callable[..., bool] | None = None,
    ) -> None:
        self._info = info
        self._convert_fn = convert_fn
        self._detect_fn = detect_fn

    @property
    def info(self) -> MapperInfo:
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
        return _invoke_callable_mapper(
            self._convert_fn,
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=filename,
            model=model,
            agent_version=agent_version,
        )


_BUILTIN_META: dict[str, MapperInfo] = {
    "claude-code": MapperInfo(
        name="claude-code",
        label="Claude Code",
        version=__version__,
        log_roots=DEFAULT_LOG_ROOTS["claude-code"],
        description="Claude Code JSONL session transcripts.",
    ),
    "codex": MapperInfo(
        name="codex",
        label="Codex CLI",
        version=__version__,
        log_roots=DEFAULT_LOG_ROOTS["codex"],
        description="OpenAI Codex CLI rollout and transcript logs.",
    ),
}


def _load_claude_code_mapper() -> Mapper:
    from .claude_code import looks_like_claude_code, translate_claude_code_to_atif_events

    return _FunctionMapper(
        info=_BUILTIN_META["claude-code"],
        convert_fn=translate_claude_code_to_atif_events,
        detect_fn=looks_like_claude_code,
    )


def _load_codex_mapper() -> Mapper:
    from .codex import looks_like_codex, translate_codex_to_atif_events

    return _FunctionMapper(
        info=_BUILTIN_META["codex"],
        convert_fn=translate_codex_to_atif_events,
        detect_fn=looks_like_codex,
    )


_BUILTIN_LOADERS: dict[str, Callable[[], Mapper]] = {
    "claude-code": _load_claude_code_mapper,
    "codex": _load_codex_mapper,
}


def _is_builtin_ep_value(ep_value: str) -> bool:
    return ep_value == "atif.adapters" or ep_value.startswith(("atif.adapters.", "atif.adapters:"))


def _coerce_entry_point_mapper(
    name: str, loaded: Any, ep_value: str, *, version: str = "0.0.0"
) -> Mapper:
    if isinstance(loaded, type):
        loaded = loaded()
    if isinstance(loaded, Mapper):
        return loaded
    if callable(loaded):
        return _FunctionMapper(
            info=MapperInfo(
                name=normalize_agent_name(name),
                label=name,
                version=version,
                description=f"Plugin mapper loaded from {ep_value}",
                source="plugin",
            ),
            convert_fn=loaded,
        )
    raise TypeError(
        f"Entry point {name!r} ({ep_value}) in group {ENTRY_POINT_GROUP!r} "
        f"must resolve to a Mapper or callable, got {type(loaded).__name__}."
    )


def _iter_entry_points() -> Sequence[metadata.EntryPoint]:
    return tuple(metadata.entry_points(group=ENTRY_POINT_GROUP))


def _ep_version(ep: metadata.EntryPoint) -> str:
    return str(getattr(getattr(ep, "dist", None), "version", None) or "0.0.0")


def list_mappers() -> list[MapperInfo]:
    """Return metadata for all built-in and installed plugin mappers."""
    found: dict[str, MapperInfo] = dict(_BUILTIN_META)
    for ep in _iter_entry_points():
        key = normalize_agent_name(ep.name)
        if key in found and _is_builtin_ep_value(ep.value):
            continue
        found[key] = MapperInfo(
            name=key,
            label=ep.name,
            version=_ep_version(ep),
            description=f"Plugin mapper ({ep.value})",
            source="plugin",
        )
    return [found[k] for k in sorted(found)]


def get_mapper(name: str) -> Mapper:
    """Resolve a mapper by harness name (built-in or ``atif.mappers`` entry point)."""
    key = normalize_agent_name(name)
    for ep in _iter_entry_points():
        if normalize_agent_name(ep.name) == key and not _is_builtin_ep_value(ep.value):
            return _coerce_entry_point_mapper(ep.name, ep.load(), ep.value, version=_ep_version(ep))
    loader = _BUILTIN_LOADERS.get(key)
    if loader is not None:
        return loader()
    for ep in _iter_entry_points():
        if normalize_agent_name(ep.name) == key:
            return _coerce_entry_point_mapper(ep.name, ep.load(), ep.value, version=_ep_version(ep))
    available = ", ".join(m.name for m in list_mappers())
    raise UnsupportedFormatError(f"Unknown mapper {name!r}. Available mappers: {available}")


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


def detect_mapper(sample: str | bytes | Path, *, filename: str = "") -> str | None:
    """Return the first registered mapper name that recognizes ``sample``, or ``None``."""
    raw = _read_detect_sample(sample) if isinstance(sample, Path) else sample
    eff_name = filename or (str(sample) if isinstance(sample, Path) else "")
    for info in list_mappers():
        try:
            mapper = get_mapper(info.name)
            if mapper.detect(raw, filename=eff_name):
                return info.name
        except Exception:
            continue
    return None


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
    eff_name = filename or (str(source) if isinstance(source, Path) else "")
    resolved_agent = agent
    if not resolved_agent:
        if isinstance(source, (str, bytes, Path)):
            resolved_agent = detect_mapper(source, filename=eff_name)
        if not resolved_agent:
            raise UnsupportedFormatError(
                "Could not auto-detect agent harness format; pass agent=<name> explicitly."
            )
    raw_data, eff_name = _read_source(source, filename)
    mapper = get_mapper(resolved_agent)
    events = list(
        mapper.convert(
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=eff_name,
            model=model,
            agent_version=agent_version,
        )
    )
    return _apply_hints(events, model=model, agent_version=agent_version)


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
) -> Any:
    """Convert a native agent log into a consolidated, hydrated ``AtifTrajectoriesDocument``.

    Requires ``atif[pydantic]``; raises :class:`~atif.errors.MissingExtraError` otherwise.
    """
    from atif.adapters._common.events import consolidate_events

    events = convert_to_events(
        source,
        agent=agent,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        model=model,
        agent_version=agent_version,
    )
    return consolidate_events(events, bundle=True, self_contained=self_contained)


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ClaudeCodeTranslator": ("claude_code", "ClaudeCodeTranslator"),
    "CodexTranslator": ("codex", "CodexTranslator"),
    "looks_like_claude_code": ("claude_code", "looks_like_claude_code"),
    "looks_like_codex": ("codex", "looks_like_codex"),
    "translate_claude_code_to_atif_events": (
        "claude_code",
        "translate_claude_code_to_atif_events",
    ),
    "translate_codex_to_atif_events": ("codex", "translate_codex_to_atif_events"),
}

__all__ = [
    "DEFAULT_LOG_ROOTS",
    "ENTRY_POINT_GROUP",
    "ClaudeCodeTranslator",
    "CodexTranslator",
    "DiscoveredSession",
    "Mapper",
    "MapperInfo",
    "convert",
    "convert_to_events",
    "detect_mapper",
    "discover_sessions",
    "existing_log_roots",
    "get_mapper",
    "list_mappers",
    "looks_like_claude_code",
    "looks_like_codex",
    "normalize_agent_name",
    "translate_claude_code_to_atif_events",
    "translate_codex_to_atif_events",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        mod = importlib.import_module(f".{target[0]}", __name__)
        val = getattr(mod, target[1])
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

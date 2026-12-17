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

"""Local native session discovery helpers for supported agent harnesses."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_LOG_ROOTS: dict[str, tuple[str, ...]] = {
    "claude-code": ("~/.claude", "~/.config/claude"),
    "codex": ("~/.codex",),
}


def normalize_agent_name(name: str) -> str:
    """Normalize a harness identifier to lowercase hyphen-separated form."""
    return name.strip().lower().replace("_", "-")


@dataclass(frozen=True, slots=True)
class DiscoveredSession:
    """A native agent session log file discovered on the local filesystem."""

    agent: str
    path: Path
    mtime: float
    size: int


def _is_dir_no_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _dedup_roots(raw_roots: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for p in raw_roots:
        if not _is_dir_no_symlink(p):
            continue
        rp = os.path.realpath(p)
        if rp not in seen:
            seen.add(rp)
            found.append(p)
    return found


def _walk_jsonl(
    root: Path,
    agent: str,
    out: list[DiscoveredSession],
    *,
    max_depth: int = 5,
    skip_dirs: frozenset[str] = frozenset(),
    seen_files: set[str] | None = None,
) -> None:
    if not _is_dir_no_symlink(root):
        return
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        if len(cur.parts) - base_depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d not in skip_dirs and not (cur / d).is_symlink()]
        for fn in filenames:
            if not fn.endswith(".jsonl") or fn.endswith((".atif.jsonl", ".atif-e.jsonl")):
                continue
            fp = cur / fn
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                continue
            if seen_files is not None:
                rp = os.path.realpath(fp)
                if rp in seen_files:
                    continue
                seen_files.add(rp)
            out.append(DiscoveredSession(agent=agent, path=fp, mtime=st.st_mtime, size=st.st_size))


def discover_in_roots(
    agent: str,
    roots: Sequence[Path] | None,
    default_roots: Sequence[str],
    *,
    subdirs: Sequence[str] = (),
    skip_dirs: frozenset[str] = frozenset(),
    max_depth: int = 5,
    seen_files: set[str] | None = None,
) -> list[DiscoveredSession]:
    """Walk native JSONL session files under explicit ``roots`` or ``default_roots``."""
    scan_roots = (
        _dedup_roots(roots)
        if roots is not None
        else _dedup_roots(Path(raw).expanduser() for raw in default_roots)
    )
    out: list[DiscoveredSession] = []
    seen = seen_files if seen_files is not None else set()
    for root in scan_roots:
        targets = [root / sub for sub in subdirs if _is_dir_no_symlink(root / sub)]
        if not targets:
            targets = [root]
        for target in targets:
            _walk_jsonl(
                target,
                agent,
                out,
                max_depth=max_depth,
                skip_dirs=skip_dirs,
                seen_files=seen,
            )
    out.sort(key=lambda s: (s.mtime, str(s.path)), reverse=True)
    return out


def existing_log_roots(agent: str) -> list[Path]:
    """Return expanded, existing non-symlink default log roots for ``agent``."""
    from . import get_adapter

    key = normalize_agent_name(agent)
    try:
        raw_roots = get_adapter(key).info.log_roots
    except Exception:
        raw_roots = DEFAULT_LOG_ROOTS.get(key, ())
    return _dedup_roots(Path(raw).expanduser() for raw in raw_roots)


def _discover_for_adapter(
    adapter: Any,
    *,
    roots: Sequence[Path] | None,
    seen_files: set[str],
) -> list[DiscoveredSession]:
    discover_fn = getattr(adapter, "discover", None)
    if callable(discover_fn):
        raw_items = list(discover_fn(roots))
    else:
        raw_items = discover_in_roots(
            adapter.info.name,
            roots,
            adapter.info.log_roots,
        )
    out: list[DiscoveredSession] = []
    for item in raw_items:
        rp = os.path.realpath(item.path)
        if rp in seen_files:
            continue
        seen_files.add(rp)
        out.append(
            item
            if item.agent
            else DiscoveredSession(
                agent=adapter.info.name,
                path=item.path,
                mtime=item.mtime,
                size=item.size,
            )
        )
    return out


def discover_sessions(
    agent: str | None = None,
    *,
    roots: Sequence[Path] | None = None,
    limit: int | None = None,
) -> list[DiscoveredSession]:
    """Discover recent local session files sorted newest-first across registered adapters."""
    from . import detect_adapter, get_adapter, list_adapters

    norm_agent = normalize_agent_name(agent) if agent else None
    explicit_roots = tuple(_dedup_roots(roots)) if roots is not None else None
    results: list[DiscoveredSession] = []
    seen_files: set[str] = set()

    if norm_agent is not None:
        adapter = get_adapter(norm_agent)
        results.extend(_discover_for_adapter(adapter, roots=explicit_roots, seen_files=seen_files))
    elif explicit_roots is None:
        for info in list_adapters():
            try:
                adapter = get_adapter(info.name)
                results.extend(_discover_for_adapter(adapter, roots=None, seen_files=seen_files))
            except Exception:
                continue
    else:
        detected_cache: dict[str, str | None] = {}
        for info in list_adapters():
            try:
                adapter = get_adapter(info.name)
                candidates = _discover_for_adapter(adapter, roots=explicit_roots, seen_files=set())
            except Exception:
                continue
            for cand in candidates:
                rp = os.path.realpath(cand.path)
                if rp in seen_files:
                    continue
                if rp not in detected_cache:
                    detected_cache[rp] = detect_adapter(cand.path)
                if detected_cache[rp] == adapter.info.name:
                    seen_files.add(rp)
                    results.append(
                        DiscoveredSession(
                            agent=adapter.info.name,
                            path=cand.path,
                            mtime=cand.mtime,
                            size=cand.size,
                        )
                    )

    results.sort(key=lambda s: (s.mtime, str(s.path)), reverse=True)
    if limit is not None and limit >= 0:
        return results[:limit]
    return results


__all__ = [
    "DEFAULT_LOG_ROOTS",
    "DiscoveredSession",
    "discover_in_roots",
    "discover_sessions",
    "existing_log_roots",
    "normalize_agent_name",
]

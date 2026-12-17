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
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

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
            dirnames[:] = [d for d in dirnames if not (cur / d).is_symlink()]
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


def existing_log_roots(agent: str) -> list[Path]:
    """Return expanded, existing non-symlink default log roots for ``agent``."""
    key = normalize_agent_name(agent)
    return _dedup_roots(Path(raw).expanduser() for raw in DEFAULT_LOG_ROOTS.get(key, ()))


def discover_sessions(
    agent: str | None = None,
    *,
    roots: tuple[Path, ...] | None = None,
    limit: int | None = None,
) -> list[DiscoveredSession]:
    """Discover recent local session files sorted newest-first."""
    norm_agent = normalize_agent_name(agent) if agent else None
    results: list[DiscoveredSession] = []
    seen_files: set[str] = set()
    if roots is not None and norm_agent is None:
        from . import detect_mapper

        candidates: list[DiscoveredSession] = []
        for root in _dedup_roots(roots):
            _walk_jsonl(root, "", candidates, seen_files=seen_files)
        for cand in candidates:
            detected = detect_mapper(cand.path)
            if detected:
                results.append(
                    DiscoveredSession(
                        agent=detected,
                        path=cand.path,
                        mtime=cand.mtime,
                        size=cand.size,
                    )
                )
    else:
        targets = [norm_agent] if norm_agent else sorted(DEFAULT_LOG_ROOTS)
        for name in targets:
            scan_roots = _dedup_roots(roots) if roots is not None else existing_log_roots(name)
            for root in scan_roots:
                if name == "claude-code":
                    sub = root / "projects"
                    _walk_jsonl(
                        sub if _is_dir_no_symlink(sub) else root,
                        name,
                        results,
                        seen_files=seen_files,
                    )
                elif name == "codex":
                    sub = root / "sessions"
                    _walk_jsonl(
                        sub if _is_dir_no_symlink(sub) else root,
                        name,
                        results,
                        seen_files=seen_files,
                    )
                else:
                    _walk_jsonl(root, name, results, seen_files=seen_files)
    results.sort(key=lambda s: (s.mtime, str(s.path)), reverse=True)
    if limit is not None and limit >= 0:
        return results[:limit]
    return results


__all__ = [
    "DEFAULT_LOG_ROOTS",
    "DiscoveredSession",
    "discover_sessions",
    "existing_log_roots",
    "normalize_agent_name",
]

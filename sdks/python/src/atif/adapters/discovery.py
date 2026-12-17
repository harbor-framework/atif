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
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LOG_ROOTS: dict[str, tuple[str, ...]] = {
    "claude-code": ("~/.claude", "~/.config/claude"),
    "codex": ("~/.codex",),
}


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


def _walk_jsonl(
    root: Path, agent: str, out: list[DiscoveredSession], *, max_depth: int = 5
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
            out.append(DiscoveredSession(agent=agent, path=fp, mtime=st.st_mtime, size=st.st_size))


def existing_log_roots(agent: str) -> list[Path]:
    """Return expanded, existing non-symlink default log roots for ``agent``."""
    found: list[Path] = []
    seen: set[str] = set()
    for raw in DEFAULT_LOG_ROOTS.get(agent, ()):
        p = Path(raw).expanduser()
        if not _is_dir_no_symlink(p):
            continue
        rp = os.path.realpath(p)
        if rp not in seen:
            seen.add(rp)
            found.append(p)
    return found


def discover_sessions(
    agent: str | None = None,
    *,
    roots: tuple[Path, ...] | None = None,
    limit: int | None = None,
) -> list[DiscoveredSession]:
    """Discover recent local session files sorted newest-first."""
    targets = [agent] if agent else sorted(DEFAULT_LOG_ROOTS)
    results: list[DiscoveredSession] = []
    for name in targets:
        scan_roots = (
            list(roots)
            if roots is not None
            else [Path(r).expanduser() for r in DEFAULT_LOG_ROOTS.get(name, ())]
        )
        for root in scan_roots:
            if name == "claude-code":
                sub = root / "projects"
                _walk_jsonl(sub if _is_dir_no_symlink(sub) else root, name, results)
            elif name == "codex":
                sub = root / "sessions"
                _walk_jsonl(sub if _is_dir_no_symlink(sub) else root, name, results)
            else:
                _walk_jsonl(root, name, results)
    results.sort(key=lambda s: (s.mtime, str(s.path)), reverse=True)
    if limit is not None and limit >= 0:
        return results[:limit]
    return results


__all__ = [
    "DEFAULT_LOG_ROOTS",
    "DiscoveredSession",
    "discover_sessions",
    "existing_log_roots",
]

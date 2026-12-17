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

"""Antigravity harness adapter converting native brain/transcript logs to ATIF v2.0."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from atif._version import __version__
from atif.adapters import AdapterInfo
from atif.adapters._common import apply_hints
from atif.adapters._common._helpers import UUID_FULL_RE
from atif.adapters.discovery import (
    DEFAULT_LOG_ROOTS,
    DiscoveredSession,
    _dedup_roots,
    _is_dir_no_symlink,
    _walk_jsonl,
)

from .parser import looks_like_antigravity
from .runner import translate_antigravity_to_atif_events


def _scan_antigravity_brain(
    brain_dir: Path,
    agent: str,
    out: list[DiscoveredSession],
    *,
    seen_files: set[str] | None = None,
) -> None:
    try:
        entries = list(os.scandir(brain_dir))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False) or not UUID_FULL_RE.match(entry.name):
                continue
        except OSError:
            continue
        conv_dir = Path(entry.path)
        candidates: list[Path] = []
        sys_gen = conv_dir / ".system_generated"
        logs_dir = sys_gen / "logs"
        if _is_dir_no_symlink(sys_gen) and _is_dir_no_symlink(logs_dir):
            candidates.extend([logs_dir / "transcript_full.jsonl", logs_dir / "transcript.jsonl"])
        candidates.extend([conv_dir / "transcript_full.jsonl", conv_dir / "transcript.jsonl"])
        for fp in candidates:
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                if seen_files is not None:
                    rp = os.path.realpath(fp)
                    if rp in seen_files:
                        break
                    seen_files.add(rp)
                out.append(
                    DiscoveredSession(agent=agent, path=fp, mtime=st.st_mtime, size=st.st_size)
                )
                break


class AntigravityAdapter:
    """Built-in ATIF v2.0 adapter for Antigravity agent transcript JSONL logs."""

    _applies_hints = True

    @property
    def info(self) -> AdapterInfo:
        return AdapterInfo(
            name="antigravity",
            label="Antigravity",
            version=__version__,
            log_roots=DEFAULT_LOG_ROOTS["antigravity"],
            description="Antigravity agent transcript JSONL logs.",
            source="builtin",
        )

    def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
        del filename
        text = (
            raw_data.decode("utf-8", errors="replace")
            if isinstance(raw_data, (bytes, bytearray))
            else raw_data
        )
        return bool(looks_like_antigravity(text))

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
        events = translate_antigravity_to_atif_events(
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=filename,
        )
        return apply_hints(events, model=model, agent_version=agent_version)

    def discover(self, roots: Sequence[Path] | None = None) -> list[DiscoveredSession]:
        """Discover Antigravity logs, preferring ``transcript_full.jsonl`` under ``brain/<uuid>``."""
        scan_roots = (
            _dedup_roots(roots)
            if roots is not None
            else _dedup_roots(Path(raw).expanduser() for raw in self.info.log_roots)
        )
        out: list[DiscoveredSession] = []
        seen: set[str] = set()
        for root in scan_roots:
            brain = root / "brain"
            if _is_dir_no_symlink(brain):
                _scan_antigravity_brain(brain, self.info.name, out, seen_files=seen)
            elif root.name == "brain":
                _scan_antigravity_brain(root, self.info.name, out, seen_files=seen)
            else:
                _walk_jsonl(root, self.info.name, out, seen_files=seen)
        out.sort(key=lambda s: (s.mtime, str(s.path)), reverse=True)
        return out


__all__ = ["AntigravityAdapter"]

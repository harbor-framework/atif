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

"""Read OpenCode's pre-1.2 JSON-folder session storage."""

from __future__ import annotations

import os
import stat
import warnings
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import parse_iso_time
from atif.adapters.discovery import is_dir_no_symlink
from atif.adapters.protocol import PathLike, SessionRef

from .norm import as_str, load_json_dict, root_session_id, vcs_from_project
from .parser import OpenCodeSessionPayload

_SESSION = "session"
_MESSAGE = "message"
_PART = "part"


def _is_reg(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _read_json(path: Path) -> dict[str, Any] | None:
    if not _is_reg(path):
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return load_json_dict(raw)


def is_storage_root(path: Path) -> bool:
    """Return ``True`` when ``path`` is a pre-1.2 ``storage/`` directory."""
    return (
        is_dir_no_symlink(path)
        and is_dir_no_symlink(path / _SESSION)
        and is_dir_no_symlink(path / _MESSAGE)
    )


def session_file_for(path: Path) -> Path | None:
    """Return ``path`` when it is directly a ``storage/session/<project>/<session>.json`` file."""
    loc = Path(os.path.abspath(path.expanduser()))
    if loc.suffix != ".json" or not _is_reg(loc):
        return None
    proj = loc.parent
    if (
        proj.parent.name == _SESSION
        and is_dir_no_symlink(proj)
        and is_storage_root(proj.parent.parent)
    ):
        return loc
    return None


def listdir(directory: Path, *, warn: bool = False) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        if warn:
            warnings.warn(
                f"Unable to read OpenCode data directory {directory}: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
        return []


def _safe_segment(value: str) -> bool:
    return bool(value) and "/" not in value and "\\" not in value and value not in (".", "..")


def _safe_json_path(root: Path, subdir: str, stem: str) -> Path | None:
    if not (_safe_segment(subdir) and _safe_segment(stem)):
        return None
    parent = root / subdir
    if not is_dir_no_symlink(parent):
        return None
    return parent / f"{stem}.json"


def _json_files(directory: Path) -> list[Path]:
    if not is_dir_no_symlink(directory):
        return []
    return [p for p in listdir(directory) if p.suffix == ".json" and _is_reg(p)]


def _session_files(root: Path) -> list[Path]:
    base = root / _SESSION
    if not is_dir_no_symlink(base):
        return []
    return [p for project in listdir(base) for p in _json_files(project)]


def _fill_ids(record: dict[str, Any], **ids: str) -> dict[str, Any]:
    return {**record, **{k: v for k, v in ids.items() if v and not record.get(k)}}


def _created(record: dict[str, Any]) -> tuple[float, str]:
    time = record.get("time")
    dt = parse_iso_time(time.get("created")) if isinstance(time, dict) else None
    return (dt.timestamp() if dt is not None else 0.0, as_str(record.get("id")))


def load_folder_session(
    root: Path, session_id: str, *, session_path: Path | None = None
) -> OpenCodeSessionPayload:
    """Rebuild a V1 export payload from ``storage/session|message|part`` files."""
    if session_path is None:
        session_path = next((p for p in _session_files(root) if p.stem == session_id), None)
    if session_path is None or (info := _read_json(session_path)) is None:
        raise FileNotFoundError(f"OpenCode session {session_id!r} not found.")
    info = _fill_ids(info, id=session_id, projectID=session_path.parent.name)
    if not info.get("share"):
        for subdir in ("session_share", "share"):
            sidecar_path = _safe_json_path(root, subdir, session_id)
            if (
                sidecar_path
                and (sidecar := _read_json(sidecar_path))
                and (url := as_str(sidecar.get("url")))
            ):
                info["share"] = {"url": url}
                break
    messages: list[dict[str, Any]] = []
    msg_dir = (
        root / _MESSAGE / session_id
        if is_dir_no_symlink(root / _MESSAGE) and _safe_segment(session_id)
        else None
    )
    part_root_ok = is_dir_no_symlink(root / _PART)
    for msg_path in _json_files(msg_dir) if msg_dir is not None else ():
        if (msg := _read_json(msg_path)) is None:
            continue
        mid = msg_path.stem
        parts = (
            [
                _fill_ids(part, id=p.stem, messageID=mid, sessionID=session_id)
                for p in _json_files(root / _PART / mid)
                if (part := _read_json(p)) is not None
            ]
            if part_root_ok and _safe_segment(mid)
            else []
        )
        parts.sort(key=lambda part: as_str(part.get("id")))
        messages.append({"info": _fill_ids(msg, id=mid, sessionID=session_id), "parts": parts})
    messages.sort(key=lambda item: _created(item["info"]))
    parent_id, project_id = as_str(info.get("parentID")), as_str(info.get("projectID"))
    proj_path = _safe_json_path(root, "project", project_id) if project_id else None
    return OpenCodeSessionPayload(
        "v1",
        info,
        messages,
        source="json_store",
        vcs=vcs_from_project(_read_json(proj_path)) if proj_path is not None else None,
        root_id=_root_id(root, session_id, parent_id) if parent_id else session_id,
    )


def load_folder_session_from_path(path: Path) -> OpenCodeSessionPayload | None:
    """Load a folder session when ``path`` is its session JSON file."""
    session = session_file_for(path)
    if session is None:
        return None
    return load_folder_session(session.parent.parent.parent, session.stem, session_path=session)


def _root_id(root: Path, session_id: str, first_parent: str) -> str:
    sessions = {path.stem: path for path in _session_files(root)}

    def parent_of(sid: str) -> str:
        if sid == session_id:
            return first_parent
        info = _read_json(sessions[sid]) if sid in sessions else None
        return as_str(info.get("parentID")) if info else ""

    return root_session_id(session_id, parent_of)


def _collect_session_files(
    root: Path,
    session_path: Path,
    *,
    messages: Sequence[Path] | None = None,
    info: Mapping[str, Any] | None = None,
) -> tuple[Path, ...]:
    session_id = session_path.stem
    if messages is None:
        msg_files = (
            _json_files(root / _MESSAGE / session_id)
            if is_dir_no_symlink(root / _MESSAGE) and _safe_segment(session_id)
            else []
        )
    else:
        msg_files = messages
    part_root_ok = is_dir_no_symlink(root / _PART)
    files: list[Path] = [session_path]
    for message in msg_files:
        files.append(message)
        if part_root_ok and _safe_segment(message.stem):
            files.extend(_json_files(root / _PART / message.stem))
    for subdir in ("session_share", "share"):
        if (sidecar := _safe_json_path(root, subdir, session_id)) and _is_reg(sidecar):
            files.append(sidecar)
    if info is None:
        info = _read_json(session_path) or {}
    project_ids = {session_path.parent.name, as_str(info.get("projectID"))}
    for project_id in sorted(pid for pid in project_ids if pid):
        if (proj := _safe_json_path(root, "project", project_id)) and _is_reg(proj):
            files.append(proj)
    return tuple(files)


def source_files_for_session_path(path: Path) -> tuple[Path, ...]:
    """Return every storage file read when loading ``path`` as a folder session."""
    session = session_file_for(path)
    if session is None:
        return ()
    return _collect_session_files(session.parent.parent.parent, session)


def _ref(agent: str, root: Path, session_path: Path) -> SessionRef | None:
    info = _read_json(session_path)
    if info is None:
        return None
    session_id = session_path.stem
    messages = (
        _json_files(root / _MESSAGE / session_id)
        if is_dir_no_symlink(root / _MESSAGE) and _safe_segment(session_id)
        else []
    )
    if not messages:
        return None
    files = _collect_session_files(root, session_path, messages=messages, info=info)
    size = 0
    newest_ns = 0
    session_st: os.stat_result | None = None
    for path in files:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if path == session_path:
            session_st = st
        size += st.st_size
        newest_ns = max(newest_ns, st.st_mtime_ns)
    if session_st is None:
        return None
    time = info.get("time")
    updated = (time.get("updated") or time.get("created")) if isinstance(time, dict) else None
    when = parse_iso_time(updated) if updated else None
    return SessionRef(
        session_id=session_id,
        agent=agent,
        parent_session_id=as_str(info.get("parentID")) or None,
        etag=f"folder:{len(files)}:{size}:{newest_ns}",
        modified_at=when.timestamp() if when else session_st.st_mtime,
        size=size,
        path=session_path,
        extra={"schema": "folder", "storage": str(root)},
        backing_files=files[1:],
    )


def find_folder_sessions(
    location: PathLike | None,
    agent: str,
    default_data_dirs: Sequence[Path],
    *,
    db_paths: Sequence[Path] = (),
) -> list[SessionRef]:
    """Discover pre-1.2 JSON-folder sessions at ``location`` or the default data dirs."""
    roots: list[Path] = []
    if location is not None:
        loc = Path(location).expanduser()
        if session := session_file_for(loc):
            ref = _ref(agent, session.parent.parent.parent, session)
            return [ref] if ref else []
        if is_storage_root(loc):
            roots.append(loc)
        elif not db_paths and is_dir_no_symlink(loc) and is_storage_root(loc / "storage"):
            roots.append(loc / "storage")
    elif not os.environ.get("OPENCODE_DB", "").strip():
        db_parents = {os.path.realpath(p.parent) for p in db_paths}
        for data in default_data_dirs:
            if (
                is_dir_no_symlink(data)
                and os.path.realpath(data) not in db_parents
                and is_storage_root(storage := data / "storage")
            ):
                roots.append(storage)
    found: dict[str, SessionRef] = {}
    seen_roots: set[str] = set()
    for root in roots:
        key = os.path.realpath(root)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        for session_path in _session_files(root):
            ref = _ref(agent, root, session_path)
            if ref is None:
                continue
            prev = found.get(ref.session_id)
            if prev is None or (ref.modified_at or 0.0) > (prev.modified_at or 0.0):
                found[ref.session_id] = ref
    return list(found.values())


__all__ = [
    "find_folder_sessions",
    "is_storage_root",
    "listdir",
    "load_folder_session",
    "load_folder_session_from_path",
    "session_file_for",
    "source_files_for_session_path",
]

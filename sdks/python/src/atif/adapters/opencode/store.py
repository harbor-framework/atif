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

"""Read-only access to OpenCode's SQLite session store and export files."""

from __future__ import annotations

import base64
import os
import sqlite3
import warnings
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from atif.adapters._common._helpers import parse_iso_time
from atif.adapters.discovery import is_dir_no_symlink, make_file_session_ref, walk_session_files
from atif.adapters.protocol import ConvertOptions, PathLike, SessionRef

from .folder import listdir, load_folder_session, session_file_for
from .norm import (
    MEDIA_REF_RE,
    as_seq,
    as_str,
    json_object,
    looks_like_opencode,
    root_session_id,
    vcs_from_project,
)
from .parser import SQLITE_MAGIC, OpenCodeSessionPayload
from .translator import (
    AGENT_NAME,
    V2_STEP_TYPES,
    child_action_ids,
    translate_opencode_session_to_atif_events,
)


@dataclass(frozen=True, slots=True)
class _Schema:
    name: Literal["v1", "v2"]
    session: str
    message: str
    part: str


_V2 = _Schema("v2", "session_v2", "session_message", "session_part")
_V1 = _Schema("v1", "session", "message", "part")
_SCHEMAS = {s.name: s for s in (_V2, _V1)}
_V2_STEPS = ",".join(f"'{name}'" for name in V2_STEP_TYPES)


def _open(db: Path, flags: str) -> sqlite3.Connection:
    # Path.as_uri() escapes POSIX, Windows drive, and UNC paths.
    conn = sqlite3.connect(f"{db.as_uri()}?{flags}", uri=True, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.text_factory = lambda raw: raw.decode("utf-8", errors="replace")
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except Exception:
        conn.close()
        raise
    return conn


def _is_readonly_fs_error(exc: sqlite3.OperationalError, db: Path) -> bool:
    """Whether a WAL database failed to open only because its directory is not writable."""
    code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
    if code == sqlite3.SQLITE_READONLY:
        return True
    return (
        code == sqlite3.SQLITE_CANTOPEN
        and os.access(db, os.R_OK)
        and not os.access(db.parent, os.W_OK)
    )


def _connect_readonly(db: Path) -> sqlite3.Connection:
    """Open ``db`` read-only, falling back to ``immutable=1`` on a read-only filesystem.

    SQLite may create empty ``-wal`` and ``-shm`` sidecars beside a WAL-mode database.
    """
    try:
        return _open(db, "mode=ro")
    except sqlite3.OperationalError as exc:
        if not _is_readonly_fs_error(exc, db):
            raise
        conn = _open(db, "mode=ro&immutable=1")
        wal = db.with_name(f"{db.name}-wal")
        with suppress(OSError):
            if wal.stat().st_size:
                warnings.warn(
                    f"Opening {db} read-only without uncheckpointed changes in {wal.name}.",
                    RuntimeWarning,
                    stacklevel=2,
                )
        return conn


def _is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def default_data_dirs(default_locations: Sequence[str]) -> list[Path]:
    """Return OpenCode data directories, honoring ``XDG_DATA_HOME``."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if default_locations and xdg and os.path.isabs(xdg):
        return [Path(xdg) / "opencode"]
    return [Path(loc).expanduser() for loc in default_locations]


_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")


def resolve_opencode_db_paths(
    location: PathLike | None, default_locations: Sequence[str]
) -> list[Path]:
    """Resolve existing OpenCode SQLite files the way OpenCode's ``databasePath`` does."""
    if location is not None:
        loc = Path(location).expanduser()
        candidates = (
            [
                p
                for p in listdir(loc, warn=True)
                if p.suffix.lower() in _DB_SUFFIXES and not p.is_symlink()
            ]
            if is_dir_no_symlink(loc)
            else [loc]
        )
    elif env_db := os.environ.get("OPENCODE_DB", "").strip():
        if env_db == ":memory:" or not default_locations:
            return []
        path = Path(env_db).expanduser()
        candidates = [root / path for root in default_data_dirs(default_locations)][:1]
    else:
        candidates = [
            p
            for root in default_data_dirs(default_locations)
            if is_dir_no_symlink(root)
            for p in listdir(root, warn=True)
            if not p.is_symlink()
            and (p.name == "opencode.db" or (p.name.startswith("opencode-") and p.suffix == ".db"))
        ]
    seen: dict[str, Path] = {}
    for path in candidates:
        if os.path.isfile(path) and _is_sqlite(path):
            seen.setdefault(os.path.realpath(path), path)
    return list(seen.values())


def find_export_files(location: PathLike | None, agent: str) -> list[SessionRef]:
    """Return OpenCode export or ``run --format json`` files at an explicit location."""
    if location is None:
        return []
    loc = Path(location).expanduser()
    refs: list[SessionRef] = []
    if os.path.isfile(loc):
        with suppress(OSError):
            refs.append(make_file_session_ref(agent, loc, loc.stat()))
    else:
        refs = walk_session_files(loc, agent, suffixes=(".json", ".jsonl"), max_depth=0)
    found = []
    for ref in refs:
        assert ref.path is not None
        if ref.path.suffix.lower() in _DB_SUFFIXES or session_file_for(ref.path):
            continue
        with suppress(OSError):
            with ref.path.open("rb") as fh:
                head = fh.read(65_536)
                if head.startswith(SQLITE_MAGIC):
                    continue
                if len(head) == 65_536 and b"\n" not in head:
                    head += fh.readline(16 * 1024 * 1024)
            if looks_like_opencode(head, filename=str(ref.path)):
                found.append(ref)
    return found


class _Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.conn = _connect_readonly(path)
        try:
            rows = self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            self.tables = {r["name"] for r in rows}
        except Exception:
            self.conn.close()
            raise
        self.schemas = [s for s in (_V2, _V1) if {s.session, s.message} <= self.tables]
        self.blobs: dict[str, str] = {}

    def close(self) -> None:
        with suppress(sqlite3.Error):
            self.conn.close()

    def _legacy_filter(self) -> tuple[str, tuple[str, ...]] | None:
        """Limit V1 sessions to those V2 has not yet migrated; V2 leaves the old rows behind.

        When ``kv['migration.v1-v2']`` is absent or lacks a cursor, only unmigrated V1 rows
        absent from ``session_v2`` remain visible.
        """
        state: dict[str, Any] = {}
        if "kv" in self.tables:
            row = self.conn.execute("SELECT value FROM kv WHERE key = 'migration.v1-v2'").fetchone()
            state = json_object(row["value"]) if row else {}
        if state.get("phase") == "completed":
            return None
        clause = "s.id NOT IN (SELECT id FROM session_v2)"
        if cursor := as_str(state.get("cursor")):
            return f"{clause} AND s.id < ?", (cursor,)
        return clause, ()

    def discover(self, agent: str) -> list[SessionRef]:
        refs: list[SessionRef] = []
        for schema in self.schemas:
            where, params = "1", ()
            if schema is _V1 and _V2 in self.schemas:
                legacy = self._legacy_filter()
                if legacy is None:
                    continue
                where, params = legacy
            counted = f"SUM(type IN ({_V2_STEPS}))" if schema is _V2 else "COUNT(*)"
            parts = (
                f"SELECT session_id, COUNT(*) n, MAX(time_updated) upd, SUM(LENGTH(data)) size "
                f"FROM {schema.part} GROUP BY session_id"
                if schema.part in self.tables
                else "SELECT NULL session_id, 0 n, 0 upd, 0 size"
            )
            query = (
                f"SELECT s.id, s.parent_id, s.time_created, s.time_updated, "
                f"m.n mn, m.upd mu, m.size ms, p.n pn, p.upd pu, p.size ps "
                f"FROM {schema.session} s JOIN (SELECT session_id, {counted} steps, COUNT(*) n, "
                f"MAX(time_updated) upd, SUM(LENGTH(data)) size FROM {schema.message} "
                f"GROUP BY session_id) m ON m.session_id = s.id "
                f"LEFT JOIN ({parts}) p ON p.session_id = s.id WHERE m.steps > 0 AND {where}"
            )
            for row in self.conn.execute(query, params):
                refs.append(self._ref(agent, schema, dict(row)))
        return refs

    def _ref(self, agent: str, schema: _Schema, row: dict[str, Any]) -> SessionRef:
        updated = row.get("time_updated") or row.get("time_created")
        when = parse_iso_time(updated) if updated else None
        # Timestamps have millisecond resolution, so the stored size is included to catch
        # most same-millisecond rewrites. A same-size rewrite within that millisecond is missed.
        etag = ":".join(
            str(x or 0)
            for x in (
                schema.name,
                updated,
                row["mn"],
                row["mu"],
                row["ms"],
                row["pn"],
                row["pu"],
                row["ps"],
            )
        )
        return SessionRef(
            session_id=str(row["id"]),
            agent=agent,
            parent_session_id=as_str(row.get("parent_id")) or None,
            etag=etag,
            modified_at=when.timestamp() if when else None,
            size=(row["ms"] or 0) + (row["ps"] or 0),
            extra={"db_path": str(self.path), "schema": schema.name},
            backing_files=tuple(
                self.path.with_name(self.path.name + sfx)
                for sfx in ("", "-wal", "-shm", "-journal")
            ),
        )

    def load(self, sid: str, schema: _Schema, *, hydrate: bool = True) -> OpenCodeSessionPayload:
        row = self.conn.execute(f"SELECT * FROM {schema.session} WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise FileNotFoundError(f"OpenCode session {sid!r} not found.")
        sess = dict(row)
        is_v2 = schema is _V2
        parts: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if schema.part in self.tables:
            order = "ordinal" if is_v2 else "id"
            for prow in self.conn.execute(
                f"SELECT * FROM {schema.part} WHERE session_id = ? ORDER BY {order}", (sid,)
            ):
                if part := json_object(prow["data"]):
                    # V1 dumps keep the bracket id on the row, not inside ``data``.
                    if not is_v2 and not part.get("id") and prow["id"]:
                        part["id"] = str(prow["id"])
                    parts[prow["message_id"]].append(part)
        messages: list[dict[str, Any]] = []
        order = "seq" if is_v2 else "time_created, id"
        for mrow in self.conn.execute(
            f"SELECT * FROM {schema.message} WHERE session_id = ? ORDER BY {order}", (sid,)
        ):
            data = {**json_object(mrow["data"]), "id": mrow["id"]}
            if is_v2:
                data["type"] = mrow["type"]
                if data["type"] == "assistant":
                    data["content"] = parts.get(mrow["id"], []) + list(as_seq(data.get("content")))
                if hydrate:
                    self._hydrate(data)
                messages.append(data)
            else:
                messages.append({"info": data, "parts": parts.get(mrow["id"], [])})
        parent_id = as_str(sess.get("parent_id"))
        return OpenCodeSessionPayload(
            schema.name,
            _session_info(sess, is_v2),
            messages,
            source="sqlite_store",
            vcs=self._vcs(sess.get("project_id")),
            root_id=self._root(sid, schema, parent_id) if parent_id else sid,
        )

    def _root(self, sid: str, schema: _Schema, first_parent: str) -> str:
        def parent_of(current: str) -> str:
            if current == sid:
                return first_parent
            row = self.conn.execute(
                f"SELECT parent_id FROM {schema.session} WHERE id = ?", (current,)
            ).fetchone()
            return as_str(row["parent_id"]) if row else ""

        return root_session_id(sid, parent_of)

    def _vcs(self, project_id: Any) -> dict[str, Any] | None:
        if not project_id or "project" not in self.tables:
            return None
        row = self.conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        return vcs_from_project(dict(row) if row else None)

    def _hydrate(self, msg: dict[str, Any]) -> None:
        files = list(as_seq(msg.get("files")))
        for part in as_seq(msg.get("content")):
            state = part.get("state") if isinstance(part, dict) else None
            if isinstance(state, dict):
                files.extend(as_seq(state.get("content")))
                files.extend(as_seq(state.get("attachments")))
        for item in files:
            if (
                isinstance(item, dict)
                and (ref := MEDIA_REF_RE.match(as_str(item.get("uri")) or as_str(item.get("url"))))
                and (data := self._blob(ref.group(1)))
            ):
                item["data"] = data

    def _blob(self, digest: str) -> str:
        if digest not in self.blobs:
            raw = b""
            with suppress(OSError):
                raw = (self.path.parent / "blobs" / digest).read_bytes()
            if not raw and "blob" in self.tables:
                row = self.conn.execute(
                    "SELECT data FROM blob WHERE hash = ?", (digest,)
                ).fetchone()
                if row and isinstance(row["data"], bytes):
                    raw = row["data"]
            self.blobs[digest] = base64.b64encode(raw).decode("ascii")
        return self.blobs[digest]


def _session_info(row: dict[str, Any], is_v2: bool) -> dict[str, Any]:
    """Rebuild the ``Session.Info`` shape OpenCode exports from a session row."""
    fields = {
        "id": "id",
        "project_id": "projectID",
        "parent_id": "parentID",
        "title": "title",
        "agent": "agent",
    }
    if is_v2:
        # V2 exports omit version. The session_v2 row still stores the CLI version.
        fields |= {"path": "subpath", "idle_outcome": "outcome", "version": "version"}
    else:
        fields |= {"slug": "slug", "version": "version", "directory": "directory", "path": "path"}
    info: dict[str, Any] = {key: str(row[col]) for col, key in fields.items() if row.get(col)}
    if row.get("cost") is not None:
        info["cost"] = row["cost"]
    tokens = {
        "input": row.get("tokens_input"),
        "output": row.get("tokens_output"),
        "reasoning": row.get("tokens_reasoning"),
        "cache": {"read": row.get("tokens_cache_read"), "write": row.get("tokens_cache_write")},
    }
    if any(v is not None for v in (tokens["input"], tokens["output"], tokens["reasoning"])):
        info["tokens"] = tokens
    if model := json_object(row.get("model")):
        info["model"] = model
    if is_v2:
        info["location"] = {"directory": row.get("directory") or ""}
        if fork_id := row.get("fork_session_id"):
            boundary = json_object(row.get("fork_boundary"))
            info["fork"] = {
                "sessionID": str(fork_id),
                **({"boundary": boundary} if boundary else {}),
            }
    if row.get("share_url"):
        info["share"] = {"url": str(row["share_url"])}
    info["time"] = {
        key: row[col]
        for key in ("created", "updated", "busy", "idle")
        if row.get(col := f"time_{key}") is not None
    }
    return info


class OpenCodeStoreSession:
    """Open read-only :class:`StoreSession` over OpenCode databases and export files."""

    def __init__(
        self,
        db_paths: Sequence[Path],
        *,
        agent: str = AGENT_NAME,
        explicit: bool = False,
        files: Sequence[SessionRef] = (),
        adapter: Any = None,
    ) -> None:
        self._agent, self._explicit, self._adapter = agent, explicit, adapter
        self._paths = {os.path.realpath(p): Path(os.path.realpath(p)) for p in db_paths}
        self._files = list(files)
        self._dbs: dict[str, _Database] = {}
        self._children: dict[tuple[str, str, str], dict[str, str]] = {}

    def _db(self, key: str) -> _Database:
        if key not in self._dbs:
            self._dbs[key] = _Database(self._paths[key])
        return self._dbs[key]

    def _resolve_sqlite(self, ref: SessionRef) -> tuple[str, _Schema] | None:
        key, schema = ref.extra.get("db_path"), ref.extra.get("schema")
        if isinstance(key, str) and key in self._paths and schema in _SCHEMAS:
            return key, _SCHEMAS[schema]
        return None

    def discover(self) -> list[SessionRef]:
        """Discover OpenCode sessions, newest first."""
        best: dict[str, SessionRef] = {}
        for key, path in self._paths.items():
            try:
                refs = self._db(key).discover(self._agent)
            except sqlite3.Error as exc:
                if self._explicit:
                    raise ValueError(
                        f"Failed to read OpenCode SQLite database {path}: {exc}"
                    ) from exc
                continue
            for ref in refs:
                prev = best.get(ref.session_id)
                if prev is None or (ref.modified_at or 0) > (prev.modified_at or 0):
                    best[ref.session_id] = ref
        refs = [
            *best.values(),
            *(
                r
                for r in self._files
                if r.extra.get("schema") != "folder" or r.session_id not in best
            ),
        ]
        refs.sort(key=lambda r: (r.modified_at or 0.0, r.session_id), reverse=True)
        return refs

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield ATIF v2.0 ``EventRecord`` dicts for ``ref``."""
        opts = options or ConvertOptions()
        sqlite_loc = self._resolve_sqlite(ref)
        if (
            sqlite_loc is None
            and ref.extra.get("schema") != "folder"
            and ref.path is None
            and (
                match := next((r for r in self.discover() if r.session_id == ref.session_id), None)
            )
            is not None
        ):
            ref = match
            sqlite_loc = self._resolve_sqlite(ref)
        if ref.extra.get("schema") == "folder":
            storage = as_str(ref.extra.get("storage"))
            if not storage:
                raise FileNotFoundError(f"OpenCode session {ref.session_id!r} not found.")
            root = Path(storage)
            payload = load_folder_session(root, ref.session_id, session_path=ref.path)
            self._attach_parent_action(
                payload,
                ref.session_id,
                ("folder", str(root)),
                lambda p: load_folder_session(root, p),
            )
        elif ref.path is not None and self._adapter is not None:
            if opts.filename is None:
                opts = replace(opts, filename=str(ref.path))
            with ref.path.open("rb") as fh:
                yield from self._adapter.iter_events(fh, options=opts)
            return
        elif sqlite_loc is not None:
            key, schema = sqlite_loc
            try:
                db = self._db(key)
                db.conn.execute("BEGIN")
                try:
                    payload = db.load(ref.session_id, schema)
                    self._attach_parent_action(
                        payload,
                        ref.session_id,
                        (schema.name, str(db.path)),
                        lambda p: db.load(p, schema, hydrate=False),
                    )
                finally:
                    if db.conn.in_transaction:
                        db.conn.execute("ROLLBACK")
            except sqlite3.Error as exc:
                raise ValueError(f"Failed to read OpenCode SQLite database {key}: {exc}") from exc
        else:
            raise FileNotFoundError(f"OpenCode session {ref.session_id!r} not found.")
        yield from translate_opencode_session_to_atif_events(
            payload, session_id=opts.session_id or "", trajectory_id=opts.trajectory_id or ""
        )

    def _attach_parent_action(
        self,
        payload: OpenCodeSessionPayload,
        sid: str,
        cache_prefix: tuple[str, str],
        load_parent: Callable[[str], OpenCodeSessionPayload],
    ) -> None:
        if parent := as_str(payload.info.get("parentID")):
            key = (*cache_prefix, parent)
            if key not in self._children:
                try:
                    events = translate_opencode_session_to_atif_events(load_parent(parent))
                except FileNotFoundError:
                    events = []
                self._children[key] = child_action_ids(events)
            payload.parent_action_id = self._children[key].get(sid, "")

    def close(self) -> None:
        """Close every open read-only connection."""
        for db in self._dbs.values():
            db.close()
        self._dbs.clear()
        self._children.clear()


__all__ = [
    "OpenCodeStoreSession",
    "find_export_files",
    "resolve_opencode_db_paths",
]

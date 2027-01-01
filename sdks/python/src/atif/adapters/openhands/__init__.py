# SPDX-License-Identifier: Apache-2.0
"""Import classic OpenHands trajectory event arrays, not modern SDK journals."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters._common import make_atif_event, read_stream_bounded
from atif.adapters.discovery import walk_session_files
from atif.adapters.formats import ATIF_V2_EVENTS_FORMAT
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    EmitsFormat,
    SessionRef,
)
from atif.adapters.streams import write_event_stream
from atif.findings import Finding, Severity

_NAMESPACE = "io.github.pasariga.openhands"
_MAX_BYTES = 64 * 1024 * 1024
_FILENAME = "openhands.trajectory.json"
_NATIVE_TOOL_ACTIONS = frozenset(
    {"run", "run_ipython", "read", "write", "edit", "browse", "browse_interactive", "call_tool_mcp"}
)


def _compatible_observation(action: str, observation: str) -> bool:
    # Classic browser/MCP actions use shared observation kinds. Runtime errors
    # and user rejections can terminate any action with the same native cause.
    return (
        observation == action
        or observation in {"error", "user_rejected"}
        or (action == "browse_interactive" and observation in {"browse", "download"})
        or (action == "call_tool_mcp" and observation == "mcp")
    )


def _session_id(raw: bytes) -> str:
    return "openhands-" + hashlib.sha256(raw).hexdigest()[:24]


def _translate(raw: bytes, opts: ConvertOptions) -> tuple[list[dict[str, Any]], list[Finding]]:
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty classic OpenHands event array")
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("expected OpenHands event objects")
    for row in rows:
        action, observation = row.get("action"), row.get("observation")
        if (
            not isinstance(row.get("source"), str)
            or not (
                isinstance(action, str) and action or isinstance(observation, str) and observation
            )
            or action is not None
            and not isinstance(action, str)
            or observation is not None
            and not isinstance(observation, str)
            or bool(action)
            and bool(observation)
            or row.get("message") is not None
            and not isinstance(row["message"], str)
            or row.get("content") is not None
            and not isinstance(row["content"], str)
            or row.get("success") is not None
            and not isinstance(row["success"], bool)
            or row.get("cause") is not None
            and type(row["cause"]) is not int
            or row.get("tool_call_metadata") is not None
            and not isinstance(row["tool_call_metadata"], dict)
        ):
            raise ValueError("expected classic OpenHands action or observation records")
    ids = [row.get("id") for row in rows]
    if any(type(value) is not int or value < 0 for value in ids) or len(set(ids)) != len(ids):
        raise ValueError("OpenHands event IDs must be unique nonnegative integers")

    findings: list[Finding] = []

    def warn(rule: str, message: str, eid: int | None = None) -> None:
        findings.append(
            Finding(
                rule, Severity.WARNING, message, field_path=str(eid) if eid is not None else None
            )
        )

    timestamps: list[str] = []
    naive = False
    for row in rows:
        value = row.get("timestamp")
        if not isinstance(value, str) or not ("T" in value or " " in value):
            raise ValueError("OpenHands event timestamp must be an ISO datetime")
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            naive = True
            stamp = stamp.replace(tzinfo=UTC)
        timestamps.append(stamp.astimezone(UTC).isoformat().replace("+00:00", "Z"))
    if naive:
        warn("openhands-naive-timestamp", "Naive timestamps were interpreted as UTC.")

    session = opts.session_id or _session_id(raw)
    trajectory = opts.trajectory_id or session
    records: list[dict[str, Any]] = []

    def emit(eid: str, ts: str, **payload: Any) -> None:
        records.append(
            make_atif_event(
                session_id=session,
                trajectory_id=trajectory,
                event_id=eid,
                timestamp=ts,
                **payload,
            )
        )

    emit("header", timestamps[0], trajectory={"agent": {"name": "openhands"}})
    started: dict[int, tuple[str, dict[str, Any], str]] = {}
    completed: set[int] = set()
    step_id = 0
    for row, ts in zip(rows, timestamps, strict=True):
        eid = row["id"]
        cause = row.get("cause")
        observation = row.get("observation")
        linked = observation and type(cause) is int and cause in started and cause not in completed
        if linked:
            _, start_ext, start_ts = started[cause]
            result_meta = row.get("tool_call_metadata") or {}
            if (
                result_meta
                and (
                    result_meta.get("tool_call_id") != start_ext["provider_call_id"]
                    or result_meta.get("function_name") != start_ext["function_name"]
                )
                or not _compatible_observation(start_ext["native_action"], observation)
                or observation == "error"
                and row.get("success") is True
                or datetime.fromisoformat(ts) < datetime.fromisoformat(start_ts)
            ):
                warn(
                    "openhands-conflicting-observation",
                    "Observation metadata or time conflicts with its cause.",
                    eid,
                )
                linked = False
        if linked:
            assert type(cause) is int
            action_id, start_ext, _ = started[cause]
            completed.add(cause)
            success = row.get("success")
            result_ext = {
                **start_ext,
                "result_native_event_id": eid,
                "cause": cause,
                "observation": observation,
                "success": success if isinstance(success, bool) else None,
            }
            extras = row.get("extras")
            if isinstance(extras, dict):
                metadata = extras.get("metadata")
                exit_code = (
                    metadata.get("exit_code")
                    if isinstance(metadata, dict)
                    else extras.get("exit_code")
                )
                if type(exit_code) is int:
                    result_ext["exit_code"] = exit_code
            patch: dict[str, Any] = {
                "action_id": action_id,
                "end_time": ts,
                "output": [{"text": str(row.get("content") or "")}],
                "extensions": {_NAMESPACE: result_ext},
            }
            if observation == "error":
                patch["errored"] = True
            elif isinstance(success, bool):
                patch["errored"] = not success
            elif observation == "browse" and isinstance(extras, dict):
                # Classic browser results serialize their error flag in extras.
                error = extras.get("error")
                if isinstance(error, bool):
                    patch["errored"] = error
            emit(f"result:{eid}", ts, action=patch)
            continue

        step_id += 1
        source = row.get("source")
        role = "system" if row.get("action") == "system" or source == "environment" else source
        if role not in ("system", "user", "agent"):
            warn("openhands-unknown-source", "Unrecognized event source mapped to system.", eid)
            role = "system"
        ext: dict[str, Any] = {
            "native_event_id": eid,
            "source": source,
            "action": row.get("action"),
            "observation": observation,
        }
        if observation:
            # Native observation source labels do not mean assistant authorship.
            role = "system"
            ext["unlinked_cause"] = cause
            ext["success"] = row.get("success")
            warn(
                "openhands-unlinked-observation",
                "Observation could not be uniquely linked to a preceding action.",
                eid,
            )
        content = [{"text": str(row.get("message") or "")}]
        if observation and row.get("content"):
            content.append({"text": str(row["content"])})
        meta = row.get("tool_call_metadata")
        native_only = (
            meta is None
            and role == "agent"
            and isinstance(row.get("action"), str)
            and row["action"] in _NATIVE_TOOL_ACTIONS
            and isinstance(row.get("args"), dict)
        )
        if native_only:
            meta = {"function_name": row["action"], "tool_call_id": None}
            warn(
                "openhands-native-arguments",
                "Tool action has no provider metadata; using its native name and arguments.",
                eid,
            )
        elif (
            meta is None
            and role == "agent"
            and row.get("action") not in {"system", "message", "finish", "recall"}
        ):
            if isinstance(row.get("args"), dict):
                ext["native_arguments"] = row["args"]
            warn(
                "openhands-unsupported-native-action",
                "Native action without provider metadata was retained as a step only.",
                eid,
            )
        action_id = None
        action_args: dict[str, Any] = {}
        action_name = None
        start_ext: dict[str, Any] = {}
        if row.get("action") and isinstance(meta, dict):
            function_name = meta.get("function_name")
            if role != "agent" or not isinstance(function_name, str) or not function_name.strip():
                raise ValueError("tool actions require an agent source and nonempty function name")
            action_name = function_name
            provider_id = meta.get("tool_call_id")
            if provider_id is not None and (not isinstance(provider_id, str) or not provider_id):
                raise ValueError("tool_call_id must be a nonempty string when provided")
            response = meta.get("model_response")
            choices = response.get("choices", []) if isinstance(response, dict) else []
            matches = []
            for choice in choices if isinstance(choices, list) else []:
                message = choice.get("message") if isinstance(choice, dict) else None
                calls = message.get("tool_calls") if isinstance(message, dict) else None
                for call in calls if isinstance(calls, list) else []:
                    if isinstance(call, dict) and provider_id and call.get("id") == provider_id:
                        matches.append(call)
            args: Any = row.get("args") if native_only else None
            if (
                len(matches) == 1
                and isinstance(matches[0].get("function"), dict)
                and matches[0]["function"].get("name") == action_name
            ):
                args = matches[0]["function"].get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = None
            argument_source = "native" if native_only else "provider"
            if not isinstance(args, dict):
                args = row.get("args")
                argument_source = "native"
                warn(
                    "openhands-argument-fallback",
                    "No unique valid provider arguments; using native args when available.",
                    eid,
                )
            if not isinstance(args, dict):
                args = {}
                warn("openhands-missing-arguments", "No usable tool arguments were recorded.", eid)
            action_args = args
            action_id = f"native-{eid}"
            content.append({"action_id": action_id})
            start_ext = {
                "native_event_id": eid,
                "provider_call_id": provider_id,
                "function_name": action_name,
                "native_action": row["action"],
                "arguments_source": argument_source,
            }
            started[eid] = (action_id, start_ext, ts)
        emit(
            f"step:{eid}",
            ts,
            step={
                "step_id": step_id,
                "source": role,
                "content": content,
                "extensions": {_NAMESPACE: ext},
            },
        )
        if action_id is not None:
            emit(
                f"action:{eid}",
                ts,
                action={
                    "action_id": action_id,
                    "type": "tool",
                    "name": action_name,
                    "arguments": action_args,
                    "start_time": ts,
                    "extensions": {_NAMESPACE: start_ext},
                },
            )
    return records, findings


class OpenHandsAdapter:
    """Import classic OpenHands event-array trajectories and discover named files."""

    format: ClassVar[str] = "openhands"
    default_locations: ClassVar[tuple[str, ...]] = ()
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="openhands",
        label="OpenHands Classic",
        version=__version__,
        description="Classic OpenHands trajectory event arrays.",
        source="builtin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import", "path_import", "store"),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        try:
            text = sample.decode("utf-8").lstrip()
            if not text.startswith("["):
                return False
            first, _ = json.JSONDecoder().raw_decode(text[1:].lstrip())
        except (ValueError, UnicodeDecodeError):
            return False
        shape = isinstance(first, dict) and {"id", "timestamp", "source"}.issubset(first)
        if not shape or not ("action" in first or "observation" in first):
            return False
        if filename and Path(filename).name == _FILENAME:
            return True
        try:
            rows = json.loads(sample)
        except (ValueError, UnicodeDecodeError):
            return False
        return isinstance(rows, list) and any(
            isinstance(row, dict) and "tool_call_metadata" in row for row in rows
        )

    def _read(self, stream: BinaryIO, options: ConvertOptions | None):
        opts = options or ConvertOptions()
        return _translate(
            read_stream_bounded(stream, _MAX_BYTES, label="OpenHands trajectory"), opts
        )

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        records, _ = self._read(stream, options)
        yield from records

    def import_stream(
        self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
    ) -> ConvertResult:
        records, findings = self._read(source, options)
        return write_event_stream(
            destination,
            records,
            findings=findings,
            options=options,
            meta_extensions={
                ADAPTER_EXTENSION_NAMESPACE: {"name": self.format, "version": __version__}
            },
        )

    def import_path(
        self, source: Path, destination: Path, *, options: ConvertOptions | None = None
    ) -> ConvertResult:
        if source.is_dir():
            refs = self.discover(source)
            if len(refs) != 1 or refs[0].path is None:
                raise ValueError("expected exactly one openhands.trajectory.json in directory")
            source = refs[0].path
        if destination.exists() and source.samefile(destination):
            raise ValueError("source and destination must be different files")
        from atif.adapters.engine import _atomic_file_write

        def write(path: Path) -> ConvertResult:
            with source.open("rb") as src, path.open("wb") as dst:
                return self.import_stream(src, dst, options=options)

        return _atomic_file_write(destination, write)

    def discover(self, root: Path | None = None) -> list[SessionRef]:
        if root is None:
            return []
        refs: list[SessionRef] = []
        seen: set[str] = set()
        for ref in walk_session_files(root, self.format, suffixes=(".json",)):
            if ref.path is None or ref.path.name != _FILENAME:
                continue
            try:
                with ref.path.open("rb") as stream:
                    raw = read_stream_bounded(stream, _MAX_BYTES, label="OpenHands trajectory")
            except (OSError, ValueError):
                continue
            sid = _session_id(raw)
            if sid not in seen:
                seen.add(sid)
                refs.append(replace(ref, session_id=sid))
        return refs


__all__ = ["OpenHandsAdapter"]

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

"""Shared helpers for adapter unit tests validating against the ATIF SDK."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import atif
from atif.adapters._common import canonicalize_action
from atif.findings import Severity
from atif.v2 import AtifTrajectoriesDocument

__all__ = [
    "canonicalize_action",
    "dumps_atif_jsonl",
    "loads_atif_jsonl",
    "validate_events_document_strict",
    "validate_events_strict",
    "validate_raw_record_strict",
    "validate_trajectories_document_strict",
]


def dumps_atif_jsonl(doc: AtifTrajectoriesDocument | dict[str, Any]) -> str:
    """Serialize an ATIF trajectories document to JSONL text via ``atif.dump``."""
    model = (
        doc
        if isinstance(doc, AtifTrajectoriesDocument)
        else AtifTrajectoriesDocument.model_validate(doc)
    )
    with tempfile.NamedTemporaryFile(suffix=".atif.jsonl", delete=False) as tf:
        path = Path(tf.name)
    try:
        atif.dump(model, path)
        return path.read_text(encoding="utf-8")
    finally:
        path.unlink(missing_ok=True)


def loads_atif_jsonl(text: str | bytes, *, strict: bool = False) -> AtifTrajectoriesDocument:
    """Load an ATIF trajectories JSONL string via ``atif.load_trajectories``."""
    raw = text.decode("utf-8") if isinstance(text, (bytes, bytearray)) else text
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".atif.jsonl", encoding="utf-8", delete=False
    ) as tf:
        tf.write(raw)
        path = Path(tf.name)
    try:
        doc = atif.load_trajectories(path)
        if strict:
            errors = [f for f in atif.validate(path) if f.severity == Severity.ERROR]
            if errors:
                raise ValueError(f"ATIF validation failed: {errors}")
        return doc
    finally:
        path.unlink(missing_ok=True)


def validate_trajectories_document_strict(
    doc: AtifTrajectoriesDocument | dict[str, Any],
) -> None:
    """Assert zero ``Severity.ERROR`` findings from ``atif.validate()``."""
    model = (
        doc
        if isinstance(doc, AtifTrajectoriesDocument)
        else AtifTrajectoriesDocument.model_validate(doc)
    )
    with tempfile.NamedTemporaryFile(suffix=".atif.jsonl", delete=False) as tf:
        path = Path(tf.name)
    try:
        atif.dump(model, path)
        errors = [f for f in atif.validate(path) if f.severity == Severity.ERROR]
        if errors:
            raise ValueError(f"ATIF validation failed: {errors}")
    finally:
        path.unlink(missing_ok=True)


def validate_events_strict(events: list[dict[str, Any]]) -> None:
    """Write raw ATIF-E event dicts and assert zero ``Severity.ERROR`` findings."""
    with tempfile.NamedTemporaryFile(suffix=".atif-e.jsonl", delete=False) as tf:
        path = Path(tf.name)
    try:
        with atif.EventWriter(path, auto_seq=False) as writer:
            for rec in events:
                writer.write(rec)
        errors = [f for f in atif.validate(path) if f.severity == Severity.ERROR]
        if errors:
            raise ValueError(
                f"ATIF-E validation failed: {errors}\nEvents: {json.dumps(events)[:2000]}"
            )
    finally:
        path.unlink(missing_ok=True)


def validate_events_document_strict(events: Any) -> None:
    """Validate an event list or ``AtifEventsDocument`` dict with zero ``ERROR`` findings."""
    if isinstance(events, dict) and "events" in events:
        validate_events_strict(list(events["events"]))
    elif hasattr(events, "events"):
        validate_events_strict(
            [e.model_dump(mode="json", exclude_none=True) for e in events.events]
        )
    else:
        validate_events_strict(list(events))


def validate_raw_record_strict(obj: Any) -> None:
    """Validate a single ATIF record dict or trajectories bundle strictly."""
    if isinstance(obj, AtifTrajectoriesDocument) or (
        isinstance(obj, dict) and "trajectories" in obj
    ):
        validate_trajectories_document_strict(obj)
        return
    if isinstance(obj, dict) and obj.get("type") == "event":
        validate_events_strict([obj])
        return
    if isinstance(obj, dict) and "events" in obj:
        validate_events_document_strict(obj)
        return
    validate_trajectories_document_strict(obj)

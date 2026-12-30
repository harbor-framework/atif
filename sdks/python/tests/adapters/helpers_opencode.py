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


"""Helpers and synthetic builders for OpenCode adapter tests.

Fixtures under ``fixtures/opencode/`` (9 core golden pairs + ``captures/``) are real OpenCode
sessions (``v1.19.6`` / ``v2.0.0`` / ``v2.6.7``), except ``v1_legacy.jsonl`` (``1.2.0``)
and ``captures/v2_0_compaction.jsonl`` (``2.0.0``) which were captured with a scripted
provider. Paths are scrubbed to ``/work/opencode*``; ``minimal.jsonl`` keeps full-length
``reasoningEncryptedContent`` signatures while other captures and ``*_db.sql`` dumps
truncate opaque ciphertext (>64 chars) to 64 chars, and ``v1_compaction.jsonl`` trims
repetitive ``big.txt`` filler reads. All 9 top-level fixtures keep checked-in goldens in
``test_goldens.py``; all 32 JSONL fixtures are strictly validated as ATIF-E and ATIF in
``test_opencode_parser.py``. Pinned upstream schemas live in ``docs-mintlify/guides/opencode.mdx``.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import atif
from atif import adapters

FIXTURES = Path(__file__).parent / "fixtures" / "opencode"
CAPTURES = FIXTURES / "captures"
_SEQ = itertools.count()


def fixture(name: str) -> Path:
    path = FIXTURES / f"{name}.jsonl"
    return path if path.exists() else CAPTURES / f"{name}.jsonl"


def load_export(name: str) -> dict[str, Any]:
    return json.loads(fixture(name).read_text(encoding="utf-8"))


def load_run(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in fixture(name).read_text(encoding="utf-8").splitlines()]


def encode(data: Any) -> bytes:
    if isinstance(data, list) and data and "type" in data[0]:
        return "".join(json.dumps(ev) + "\n" for ev in data).encode()
    return json.dumps(data).encode()


def validate(events: list[dict[str, Any]], tmp_path: Path) -> list[dict[str, Any]]:
    """Check that ``events`` validate as ATIF-E and return the consolidated records."""
    n = next(_SEQ)
    ev_path = tmp_path / f"events-{n}.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for ev in events:
            writer.write(ev)
    assert (found := atif.validate(ev_path)) == [], found
    doc = adapters.load(ev_path)
    out = tmp_path / f"out-{n}.atif.jsonl"
    atif.dump(doc, out)
    assert (found := atif.validate(out)) == [], found
    return [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]


def convert(
    data: str | dict[str, Any] | list[Any] | bytes, tmp_path: Path
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Convert an OpenCode input into its (trajectory, steps)."""
    raw = fixture(data).read_bytes() if isinstance(data, str) else data
    raw = raw if isinstance(raw, bytes) else encode(raw)
    records = validate(list(adapters.iter_events_bytes(raw, from_format="opencode")), tmp_path)
    return split(records)


def split(records: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    traj = next(r for r in records if r["type"] == "trajectory")
    steps = [r["step"] for r in records if r["type"] == "step"]
    return {
        "session_id": traj["session_id"],
        "id": traj["trajectory_id"],
        **traj["trajectory"],
    }, steps


def actions(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for s in steps for a in s.get("actions", [])]


def texts(step: dict[str, Any]) -> str:
    return "\n".join(c["text"] for c in step.get("content", []) if "text" in c)


def make_db(path: Path, name: str, *sql: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    script = (CAPTURES / f"{name}.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script + "".join(f";{stmt}" for stmt in sql))
    return path


def make_v2_export(
    messages: list[dict[str, Any]] | None = None,
    *,
    sid: str = "ses_v2_synth",
    cwd: str = "/work/proj",
    model: dict[str, Any] | None = None,
    info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a minimal valid V2 export payload for unit-level edge tests."""
    t0 = 1_767_225_600_000
    mdl = model or {"id": "muse-ember-1.1-free", "providerID": "opencode"}
    default_msgs: list[dict[str, Any]] = [
        {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": t0}},
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "model": dict(mdl),
            "content": [{"type": "text", "text": "hello"}],
            "finish": "stop",
            "tokens": {"input": 10, "output": 5},
            "cost": 0.0,
            "time": {"created": t0 + 10, "streamed": t0 + 30, "completed": t0 + 50},
        },
        {"id": "msg_idle", "type": "idle", "outcome": "completed", "time": {"created": t0 + 60}},
    ]
    base_info: dict[str, Any] = {
        "id": sid,
        "title": "Synthetic V2",
        "location": {"directory": cwd},
        "model": dict(mdl),
        "outcome": "completed",
        "time": {"created": t0, "updated": t0 + 60, "busy": t0 + 10, "idle": t0 + 60},
    }
    if info:
        base_info.update(info)
    return {"info": base_info, "messages": default_msgs if messages is None else messages}


def make_v1_message(
    mid: str,
    role: str,
    parts: list[dict[str, Any]],
    *,
    sid: str = "ses_v1_synth",
    created: int = 1_767_225_600_000,
    **extra: Any,
) -> dict[str, Any]:
    """Build a minimal valid V1 ``{info, parts}`` message entry."""
    time: dict[str, Any] = {"created": created}
    info: dict[str, Any] = {"id": mid, "sessionID": sid, "role": role, "time": time}
    if role == "assistant":
        time["completed"] = created + 50
        info.update(
            modelID="demo-1",
            providerID="opencode",
            agent="build",
            mode="build",
            finish="stop",
            tokens={"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            cost=0.0,
        )
    info.update(extra)
    full_parts = [
        {"id": f"prt_{mid}_{i}", "sessionID": sid, "messageID": mid, **p}
        for i, p in enumerate(parts)
    ]
    return {"info": info, "parts": full_parts}


def make_v1_export(
    messages: list[dict[str, Any]] | None = None,
    *,
    sid: str = "ses_v1_synth",
    version: str = "1.19.6",
    cwd: str = "/work/proj",
    info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a minimal valid V1 export payload for unit-level edge tests."""
    t0 = 1_767_225_600_000
    default_msgs = [
        make_v1_message("msg_u1", "user", [{"type": "text", "text": "hi"}], sid=sid, created=t0),
        make_v1_message(
            "msg_a1",
            "assistant",
            [
                {"type": "step-start"},
                {"type": "text", "text": "ok"},
                {
                    "type": "step-finish",
                    "reason": "stop",
                    "cost": 0.0,
                    "tokens": {"input": 10, "output": 5},
                },
            ],
            sid=sid,
            created=t0 + 10,
            parentID="msg_u1",
        ),
    ]
    base_info: dict[str, Any] = {
        "id": sid,
        "version": version,
        "directory": cwd,
        "title": "Synthetic V1",
        "time": {"created": t0, "updated": t0 + 60},
    }
    if info:
        base_info.update(info)
    return {"info": base_info, "messages": default_msgs if messages is None else messages}


def make_run_events(
    *,
    sid: str = "ses_run_synth",
    mid: str = "msg_run_1",
    text: str = "ok",
    start: int = 1_767_225_600_000,
) -> list[dict[str, Any]]:
    """Build a minimal valid ``opencode run --format json`` NDJSON event sequence."""
    stem = mid.removeprefix("msg_")
    return [
        {
            "type": "step_start",
            "timestamp": start,
            "sessionID": sid,
            "part": {
                "id": f"prt_{stem}_start",
                "sessionID": sid,
                "messageID": mid,
                "type": "step-start",
            },
        },
        {
            "type": "text",
            "timestamp": start + 10,
            "sessionID": sid,
            "part": {
                "id": f"prt_{stem}_text",
                "sessionID": sid,
                "messageID": mid,
                "type": "text",
                "text": text,
                "time": {"start": start + 5, "end": start + 10},
            },
        },
        {
            "type": "step_finish",
            "timestamp": start + 20,
            "sessionID": sid,
            "part": {
                "id": f"prt_{stem}_finish",
                "sessionID": sid,
                "messageID": mid,
                "type": "step-finish",
                "reason": "stop",
                "cost": 0,
                "tokens": {
                    "input": 10,
                    "output": 5,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
            },
        },
    ]

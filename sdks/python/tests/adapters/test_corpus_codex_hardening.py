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

"""Regression tests for Codex `exec --json` stream edge cases."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.codex.translator import translate_codex
from atif.v2 import AtifTrajectoriesDocument

from ._compat import dumps_atif_jsonl, loads_atif_jsonl, validate_trajectories_document_strict


def _roundtrip(raw_doc: Any) -> AtifTrajectoriesDocument:
    parsed = AtifTrajectoriesDocument.model_validate(raw_doc)
    reloaded = loads_atif_jsonl(dumps_atif_jsonl(parsed), strict=True)
    assert isinstance(reloaded, AtifTrajectoriesDocument)
    validate_trajectories_document_strict(reloaded)
    return reloaded


def test_codex_exec_json_killed_command_idless_started_and_error_dedup() -> None:
    stream = (
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "thread.started", "thread_id": "exec-edge-1"},
                {"type": "turn.started"},
                {
                    "type": "item.started",
                    "item": {
                        "type": "command_execution",
                        "command": "echo 1",
                        "aggregated_output": "",
                        "status": "in_progress",
                    },
                },
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "echo 1",
                        "aggregated_output": "1\n",
                        "exit_code": 0,
                        "status": "completed",
                    },
                },
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "echo 2",
                        "aggregated_output": "killed",
                        "exit_code": None,
                        "status": "failed",
                    },
                },
                {
                    "type": "item.started",
                    "item": {"id": "err-1", "type": "error", "message": "warn"},
                },
                {
                    "type": "item.completed",
                    "item": {"id": "err-1", "type": "error", "message": "warn"},
                },
            ]
        )
        + "\n"
    )
    doc = _roundtrip(translate_codex(stream, filename="exec-edge.jsonl"))
    traj = doc.trajectories[0]
    acts = [a for st in traj.steps for a in (st.actions or ())]
    assert [(a.name, a.output_text, a.errored) for a in acts] == [
        ("shell_command", "1\n", False),
        ("shell_command", "killed", True),
    ]
    assert acts[1].error is not None and acts[1].error.message == "killed"
    err_steps = [st for st in traj.steps if st.error is not None]
    assert (
        len(err_steps) == 1
        and err_steps[0].error is not None
        and err_steps[0].error.message == "warn"
    )

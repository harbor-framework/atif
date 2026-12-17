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

"""Round-3 review regression tests for the Antigravity adapter."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.antigravity import events as ag_events
from atif.adapters.antigravity.runner import translate_antigravity
from atif.v2 import AtifTrajectoriesDocument

_CID_1 = "11111111-1111-4111-8111-111111111111"
_CID_2 = "22222222-2222-4222-8222-222222222222"


def test_antigravity_multi_subagent_preserves_fields_and_alias_precedence() -> None:
    records_shared_role: list[dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "tool_calls": [
                {
                    "id": "sub_shared",
                    "name": "invoke_subagent",
                    "arguments": {
                        "Role": "worker",
                        "Subagents": [{"Prompt": "A"}, {"Prompt": "B"}],
                    },
                }
            ],
        },
        {
            "step_index": 1,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:05Z",
            "tool_call_id": "sub_shared",
            "content": json.dumps(
                {"subagents": [{"conversationId": _CID_1}, {"conversationId": _CID_2}]}
            ),
        },
    ]
    doc_shared = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records_shared_role, session_id="ag-shared")
    )
    act_shared = (doc_shared.trajectories[0].steps[0].actions or [])[0]
    assert (
        act_shared.canonical and act_shared.canonical.multi and act_shared.canonical.multi.actions
    )
    got_shared = [
        (s.subagent.agent_name, s.subagent.prompt, s.subagent.trajectory_id)
        for s in act_shared.canonical.multi.actions
        if s.subagent is not None
    ]
    assert got_shared == [("worker", "A", _CID_1), ("worker", "B", _CID_2)]

    # 2-subagent call returning 1 CID keeps multi with both entries.
    records_one_cid: list[dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "tool_calls": [
                {
                    "id": "sub_one",
                    "name": "invoke_subagent",
                    "arguments": {
                        "Subagents": [
                            {"Role": "planner", "Prompt": "Plan"},
                            {"Role": "verifier", "Prompt": "Verify"},
                        ]
                    },
                }
            ],
        },
        {
            "step_index": 1,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:05Z",
            "tool_call_id": "sub_one",
            "content": json.dumps({"subagents": [{"conversationId": _CID_1}]}),
        },
    ]
    doc_one = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records_one_cid, session_id="ag-one")
    )
    act_one = (doc_one.trajectories[0].steps[0].actions or [])[0]
    assert act_one.canonical and act_one.canonical.multi and act_one.canonical.multi.actions
    got_one = [
        (s.subagent.agent_name, s.subagent.prompt, s.subagent.trajectory_id)
        for s in act_one.canonical.multi.actions
        if s.subagent is not None
    ]
    assert got_one == [("planner", "Plan", _CID_1), ("verifier", "Verify", None)]

    # Child role/task overrides outer Role/description aliases without bleed-through.
    records_alias: list[dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "tool_calls": [
                {
                    "id": "sub_alias",
                    "name": "invoke_subagent",
                    "arguments": {
                        "Role": "outer",
                        "description": "outer-p",
                        "trajectory_id": _CID_1,
                        "Subagents": [
                            {"role": "inner", "task": "inner-p"},
                            {"Prompt": "B", "agent_id": _CID_2},
                            {"task": ""},
                        ],
                    },
                }
            ],
        }
    ]
    doc_alias = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records_alias, session_id="ag-alias")
    )
    act_alias = (doc_alias.trajectories[0].steps[0].actions or [])[0]
    assert act_alias.canonical and act_alias.canonical.multi and act_alias.canonical.multi.actions
    got_alias = [
        (s.subagent.agent_name, s.subagent.prompt, s.subagent.trajectory_id)
        for s in act_alias.canonical.multi.actions
        if s.subagent is not None
    ]
    assert got_alias == [
        ("inner", "inner-p", _CID_1),
        ("outer", "B", _CID_2),
        ("outer", "outer-p", _CID_1),
    ]


def test_antigravity_merge_missing_call_fields_preserves_zero_values() -> None:
    merged = ag_events._merge_missing_call_fields(
        {"model_id": "m1"},
        {"uncached_input_tokens": 0, "checkpoint_index": 0},
    )
    assert merged["model_id"] == "m1"
    assert merged["uncached_input_tokens"] == 0
    assert merged["checkpoint_index"] == 0

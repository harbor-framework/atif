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


"""Behavior of the OpenCode adapter (see ``helpers_opencode.py`` for fixture notes)."""

from __future__ import annotations

import copy
import io
import json
import random
from pathlib import Path
from typing import Any

import pytest

from atif import adapters
from atif.adapters._common._helpers import parse_iso_time
from atif.adapters.opencode import OpenCodeAdapter
from atif.adapters.opencode.translator import translate_opencode_to_atif_events

from .helpers_opencode import (
    actions,
    convert,
    fixture,
    load_export,
    load_run,
    make_run_events,
    make_v1_export,
    make_v1_message,
    make_v2_export,
    texts,
    validate,
)


def test_adapter_metadata_and_id_overrides() -> None:
    adapter = adapters.get_adapter("opencode")
    assert isinstance(adapter, OpenCodeAdapter)
    opts = adapters.ConvertOptions(session_id="s1", trajectory_id="t1")
    events = list(adapter.iter_events(io.BytesIO(fixture("minimal").read_bytes()), options=opts))
    assert {(e["session_id"], e["trajectory_id"]) for e in events} == {("s1", "t1")}


def test_minimal_v2_session(tmp_path: Path) -> None:
    traj, steps = convert("minimal", tmp_path)
    assert traj["status"] == "completed"
    assert traj["agent"] == {
        "name": "opencode",
        "role": "build",
        "model": {"name": "muse-ember-1.1-free", "provider": "opencode"},
    }
    assert [s["source"] for s in steps] == ["user", "agent", "agent"]
    src = load_export("minimal")["messages"][1]
    (tool,) = actions(steps)
    assert tool["errored"] is False
    assert tool["canonical"]["shell_command"]["exit_code"] == 0
    metrics = steps[1]["metrics"]
    tokens = src["tokens"]
    cache = tokens["cache"]["read"] + tokens["cache"]["write"]
    assert metrics["input_tokens"] == tokens["input"] + cache
    assert metrics["output_tokens"] == tokens["output"] + tokens["reasoning"]
    assert metrics["duration_ms"] == src["time"]["streamed"] - src["time"]["created"]
    assert metrics["time_to_first_token_ms"] == src["time"]["firstToken"] - src["time"]["created"]
    assert "agent_name" not in steps[1]


def test_rich_v2_tools_and_background_work(tmp_path: Path) -> None:
    traj, steps = convert("rich_session", tmp_path)
    assert steps[0]["content"][1]["source"]["uri"].startswith("data:image/png;base64,")
    acts = actions(steps)
    by_name = {a["name"]: a for a in acts}
    assert by_name["write"]["canonical"]["file_write"]["operation"] == "create"
    edit = by_name["edit"]["canonical"]["file_write"]
    assert (edit["operation"], edit["lines_added"], edit["lines_deleted"]) == ("edit", 1, 1)
    failed = next(a for a in acts if a["name"] == "shell")
    assert failed["errored"] is True
    assert failed["error"]["message"] == "Command exited with code 3"
    detached = {a["task_id"] for a in acts if a.get("task_detached")}
    results = {a["task_id"] for a in acts if a["name"].endswith(".result")}
    assert detached and detached == results
    assert by_name["subagent"]["canonical"]["subagent"]["trajectory_id"] in detached
    assert traj["final_metrics"]["total_llm_calls"] == sum(s["source"] == "agent" for s in steps)


def test_execute_failure_is_errored(tmp_path: Path) -> None:
    _, steps = convert("v2_execute_failure", tmp_path)
    (act,) = actions(steps)
    assert act["errored"] is True
    assert act["canonical"]["script_exec"]["language"] == "javascript"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("v2_denied", ["policy", "policy"]),
        ("v2_denied_run", ["policy", "policy"]),
        ("v1_denied", ["policy", "user"]),
    ],
)
def test_permission_denials(name: str, expected: list[str], tmp_path: Path) -> None:
    _, steps = convert(name, tmp_path)
    denied = [a["approval"]["authority"] for a in actions(steps) if a.get("approval")]
    assert set(expected) <= set(denied)
    if name != "v1_denied":
        assert denied == expected


@pytest.mark.parametrize("name", ["v2_error", "v2_error_run", "v1_error_run"])
def test_failed_runs_keep_cost_rollup(name: str, tmp_path: Path) -> None:
    traj, steps = convert(name, tmp_path)
    assert traj["status"] == "failed"
    assert traj["error"]
    if steps[-1]["source"] == "agent":
        assert steps[-1]["stop_reason"] == "errored"
        assert steps[-1]["error"] == traj["error"]


@pytest.mark.parametrize("name", ["v2_model_switch", "v1_model_switch"])
def test_model_switch(name: str, tmp_path: Path) -> None:
    raw = fixture(name).read_bytes()
    first = next(adapters.iter_events_bytes(raw, from_format="opencode"))
    assert first["event"]["trajectory"]["agent"]["model"]["name"] == "muse-ember-1.1-free"
    traj, steps = convert(name, tmp_path)
    models = [s["model"]["name"] for s in steps if s["source"] == "agent"]
    assert models == ["muse-ember-1.1-free", "deepseek-v4.1-flash-free"]
    assert traj["agent"]["model"]["name"] == "deepseek-v4.1-flash-free"


def test_fork_and_child_lineage(tmp_path: Path) -> None:
    fork_src = load_export("v2_fork")["info"]["fork"]
    fork, steps = convert("v2_fork", tmp_path)
    assert (fork["parent_trajectory_id"], fork["parent_reason"]) == (fork_src["sessionID"], "fork")
    assert "parent_event_id" not in fork
    assert fork["extensions"]["ai.opencode"]["fork_boundary"] == fork_src["boundary"]
    copied = [s for s in steps if s.get("original_trajectory_reason") == "fork"]
    native = [s for s in steps if "original_trajectory_id" not in s]
    assert copied and native
    assert all(s["original_trajectory_id"] == fork_src["sessionID"] for s in copied)
    assert copied[0]["source"] == "user" and native[-1]["source"] == "agent"
    events = list(
        adapters.iter_events_bytes(fixture("v2_fork").read_bytes(), from_format="opencode")
    )
    fork_steps = [e["event"]["step"] for e in events if "step" in e["event"]]
    assert any(
        s.get("original_trajectory_id") == fork_src["sessionID"]
        and s.get("original_trajectory_reason") == "fork"
        for s in fork_steps
    )
    assert any("original_trajectory_id" not in s for s in fork_steps)

    for parent, child in (("rich_session", "v2_child"), ("v1_export", "v1_child")):
        both = json.dumps([load_export(parent), load_export(child)]).encode()
        records = validate(list(adapters.iter_events_bytes(both, from_format="opencode")), tmp_path)
        trajs = {r["trajectory_id"]: r for r in records if r["type"] == "trajectory"}
        child_id = load_export(child)["info"]["id"]
        parent_id = load_export(parent)["info"]["id"]
        ref = trajs[child_id]
        assert ref["session_id"] == parent_id
        assert ref["trajectory"]["parent_reason"] == "subagent"
        launches = [
            a["action_id"]
            for r in records
            if r["type"] == "step" and r["trajectory_id"] == parent_id
            for a in r["step"].get("actions", [])
            if a.get("canonical", {}).get("subagent", {}).get("trajectory_id") == child_id
        ]
        assert [ref["trajectory"]["parent_action_id"]] == launches


@pytest.mark.parametrize(
    ("name", "end"), [("compaction", 3), ("v2_0_compaction", 3), ("v1_compaction", 3)]
)
def test_compaction(name: str, end: int, tmp_path: Path) -> None:
    traj, steps = convert(name, tmp_path)
    comps = [s for s in steps if "compaction" in s]
    assert comps
    comp = comps[0]
    assert comp["source"] == "system" and comp["model"]["name"]
    assert comp["compaction"]["trigger"] == "limit"
    assert (comp["compaction"]["step_id_start"], comp["compaction"]["step_id_end"]) == (1, end)
    assert all(c["metrics"]["cost_usd"] >= 0 for c in comps)
    if name == "v1_compaction":
        assert len(comps) == 2
        start_dt = parse_iso_time(comp["start_time"])
        end_dt = parse_iso_time(comp["end_time"])
        assert start_dt is not None and end_dt is not None and end_dt > start_dt
    if name == "v2_0_compaction":
        source = load_export(name)
        message_cost = sum(m.get("cost") or 0 for m in source["messages"])
        assert traj["extensions"]["ai.opencode"]["unattributed_cost_usd"] == pytest.approx(
            source["info"]["cost"] - message_cost
        )
        assert all("oc-session-cost" not in eid for s in steps for eid in s.get("event_ids", []))
        assert all("com.harborframework.v1" not in (s.get("extensions") or {}) for s in steps)
        assert traj["final_metrics"]["total_llm_calls"] == sum(
            s["source"] == "agent" or "metrics" in s for s in steps
        )
    assert traj["agent"]["role"] == "build"
    assert traj["status"] == "completed"


@pytest.mark.parametrize(
    ("truncate", "error", "want_stop", "want_status", "want_msg"),
    [
        (False, {"type": "aborted", "message": "Interrupted"}, "cancelled", None, None),
        (
            True,
            {"type": "aborted", "message": "Interrupted"},
            "cancelled",
            "cancelled",
            "Interrupted",
        ),
        (True, None, "errored", "failed", "Compaction failed"),
    ],
)
def test_v2_compaction_variants(
    truncate: bool,
    error: dict[str, Any] | None,
    want_stop: str,
    want_status: str | None,
    want_msg: str | None,
    tmp_path: Path,
) -> None:
    data = load_export("compaction")
    msgs = data["messages"]
    index = next(i for i, m in enumerate(msgs) if m["type"] == "compaction")
    if not truncate:
        msgs[index]["metadata"] = {"keepID": msgs[2]["id"]}
        assert convert(data, tmp_path)[1][3]["compaction"]["step_id_end"] == 2
    else:
        data["messages"] = msgs[: index + 1]
        data["info"].pop("outcome", None)
        data["info"]["time"].pop("idle", None)
        data["info"]["time"].pop("busy", None)
    comp = data["messages"][index]
    comp["status"] = "failed"
    comp.pop("summary", None)
    if error is None:
        comp.pop("error", None)
    else:
        comp["error"] = error
    traj, steps = convert(data, tmp_path)
    target = steps[-1] if truncate else steps[3]
    assert target["stop_reason"] == want_stop
    assert "boundary" not in target["compaction"]
    if want_status is not None:
        assert (traj["status"], traj["error"]["message"]) == (want_status, want_msg)


def test_v1_rich_session(tmp_path: Path) -> None:
    source = load_export("v1_export")
    first = next(m for m in source["messages"] if m["info"]["role"] == "assistant")
    start_id = next(p["id"] for p in first["parts"] if p["type"] == "step-start")
    events = list(
        adapters.iter_events_bytes(fixture("v1_export").read_bytes(), from_format="opencode")
    )
    agent_ids = [
        e["event"]["response_id"]
        for e in events
        if e["event"].get("step", {}).get("source") == "agent"
    ]
    assert agent_ids[0] == start_id
    assert first["info"]["id"] not in agent_ids
    traj, steps = convert("v1_export", tmp_path)
    assert traj["agent"]["version"] == "1.19.6"
    assert steps[2]["metrics"]["response_id"] == start_id
    assert [s["source"] for s in steps[:3]] == ["user", "system", "agent"]
    assert "Called the Read tool" in texts(steps[1])
    shells = [a for a in actions(steps) if a["name"] == "bash"]
    assert [a["error"]["message"] for a in shells] == ["Command exited with code 3"]
    write = next(a for a in actions(steps) if a["name"] == "write")
    assert write["canonical"]["file_write"]["operation"] == "edit"
    src = load_export("v1_export")["messages"][1]["info"]
    assert steps[2]["model"]["name"] == src["modelID"]
    assert steps[2]["metrics"]["duration_ms"] < src["time"]["completed"] - src["time"]["created"]


def test_legacy_v1_tokens(tmp_path: Path) -> None:
    _, steps = convert("v1_legacy", tmp_path)
    tokens = load_export("v1_legacy")["messages"][1]["info"]["tokens"]
    assert steps[1]["metrics"]["output_tokens"] == tokens["output"]


def test_v1_user_initiated_shell_and_subtask(tmp_path: Path) -> None:
    data = make_v1_export()
    t = 1_767_225_600_200
    tool = {
        "type": "tool",
        "tool": "bash",
        "callID": "c_shell",
        "state": {
            "status": "completed",
            "input": {"command": "echo hello"},
            "output": "hello\n",
            "time": {"start": t + 10, "end": t + 20},
        },
    }
    user = make_v1_message(
        "msg_shell_u",
        "user",
        [
            {
                "type": "text",
                "text": "The following tool was executed by the user",
                "synthetic": True,
            }
        ],
        created=t,
    )
    run = make_v1_message(
        "msg_shell_a", "assistant", [tool], created=t + 10, parentID="msg_shell_u"
    )
    sub_user = make_v1_message(
        "msg_sub_u",
        "user",
        [
            {
                "type": "subtask",
                "prompt": "look around",
                "description": "explore",
                "agent": "explore",
            }
        ],
        created=t + 100,
    )
    task = {
        **tool,
        "tool": "task",
        "callID": "c_task",
        "state": {
            **tool["state"],
            "input": {
                "prompt": "look around",
                "description": "explore",
                "subagent_type": "explore",
            },
            "metadata": {"sessionId": "ses_child"},
        },
    }
    sub_run = make_v1_message(
        "msg_sub_a",
        "assistant",
        [task],
        created=t + 110,
        parentID="msg_sub_u",
        agent="explore",
        mode="explore",
    )
    data["messages"] += [user, run, sub_user, sub_run]
    traj, steps = convert(data, tmp_path)
    assert [s["source"] for s in steps[2:]] == ["user", "user", "user"]
    assert texts(steps[2]) == "!echo hello"
    assert texts(steps[3]) == "explore\nlook around"
    assert steps[4]["actions"][0]["canonical"]["subagent"]["trajectory_id"] == "ses_child"
    assert traj["agent"]["role"] == "build"
    assert traj["final_metrics"]["total_llm_calls"] == 1


def test_v1_retry_and_error_after_finish(tmp_path: Path) -> None:
    data = make_v1_export()
    last = data["messages"][-1]
    last["parts"].insert(0, {**last["parts"][0], "id": "prt_retry"})
    last["info"]["error"] = {
        "name": "StructuredOutputError",
        "data": {"message": "Model did not produce structured output", "retries": 0},
    }
    traj, steps = convert(data, tmp_path)
    assert steps[-1]["metrics"]["retry_count"] == 1
    assert steps[-1]["stop_reason"] == "errored"
    assert traj["status"] == "failed"


def test_v1_background_task_result(tmp_path: Path) -> None:
    data = make_v1_export()
    text = '<task id="ses_bg" state="error">\n<task_error>\nboom\n</task_error>\n</task>'
    data["messages"].append(
        make_v1_message(
            "msg_bg",
            "user",
            [{"type": "text", "text": text, "synthetic": True}],
            created=1_767_225_600_200,
        )
    )
    _, steps = convert(data, tmp_path)
    result = steps[-1]["actions"][0]
    assert (result["task_id"], result["errored"]) == ("ses_bg", True)


def test_running_v2_session_ignores_stale_outcome(tmp_path: Path) -> None:
    data = make_v2_export()
    later = data["info"]["time"]["idle"] + 1000
    data["messages"].append(
        {"id": "msg_next", "type": "user", "text": "again", "time": {"created": later}}
    )
    assert convert(data, tmp_path)[0]["status"] == "running"

    # V2.0 records no idle marker and no time.busy.
    data["messages"] = [m for m in data["messages"] if m["type"] != "idle"]
    del data["info"]["time"]["busy"]
    assert convert(data, tmp_path)[0]["status"] == "running"
    data["messages"].pop()
    assert convert(data, tmp_path)[0]["status"] == "completed"

    data = make_v2_export()
    data["info"]["time"]["busy"] = later
    assert convert(data, tmp_path)[0]["status"] == "running"


def test_interrupted_v2_session_keeps_error(tmp_path: Path) -> None:
    data = make_v2_export()
    last, idle = data["messages"][1], data["messages"][2]
    last.update(finish="error", error={"type": "aborted", "message": "Session interrupted: user"})
    idle["outcome"] = data["info"]["outcome"] = "interrupted"
    traj, steps = convert(data, tmp_path)
    assert steps[-1]["stop_reason"] == "cancelled"
    assert (traj["status"], traj["error"]) == ("cancelled", steps[-1]["error"])


def test_v2_location_variant_and_reasoning(tmp_path: Path) -> None:
    data = make_v2_export(cwd="/work/orig")
    first = data["messages"][1]
    t = first["time"]["completed"]
    first["model"] = {**first["model"], "variant": "high"}
    first["content"] = [
        {"type": "reasoning", "text": "a", "native": {"signature": "sig-a"}},
        {"type": "reasoning", "text": "", "native": {"redactedData": "enc"}},
        {"type": "text", "text": "done"},
    ]
    data["messages"][2:2] = [
        {
            "id": "msg_loc",
            "type": "location-switched",
            "location": {"directory": "/elsewhere"},
            "previous": {"location": {"directory": "/work/orig"}},
            "time": {"created": t},
        },
        {
            "id": "msg_a2",
            "type": "assistant",
            "model": {"id": "muse-ember-1.1-free", "providerID": "opencode"},
            "content": [
                {
                    "type": "tool",
                    "id": "call_sh",
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": "pwd"},
                        "output": "/elsewhere\n",
                    },
                    "time": {"created": t + 10, "ran": t + 20, "completed": t + 30},
                }
            ],
            "finish": "stop",
            "tokens": {"input": 10, "output": 5},
            "cost": 0.0,
            "time": {"created": t + 5, "streamed": t + 15, "completed": t + 35},
        },
    ]
    data["info"]["location"] = {"directory": "/elsewhere"}
    traj, steps = convert(data, tmp_path)
    assert traj["agent"]["model"]["parameters"] == {}
    assert traj["environments"][0]["cwd"] == "/elsewhere"
    assert [c.get("reasoning") for c in steps[1]["content"][:2]] == [
        {"text": "a", "signature": "sig-a"},
        {"signature": "enc"},
    ]
    shell = next(a for a in actions(steps) if a["name"] == "shell")
    assert shell["canonical"]["shell_command"]["cwd"] == "/elsewhere"


def test_v2_shell_message_and_skill(tmp_path: Path) -> None:
    data = make_v2_export()
    data["messages"][0]["skills"] = [{"id": "sk", "name": "Sk", "text": "skill body"}]
    t = data["info"]["time"]["idle"] + 10
    data["messages"].append(
        {
            "id": "msg_sh",
            "type": "shell",
            "shellID": "sh_1",
            "command": "sleep 9",
            "status": "timeout",
            "output": {"output": "", "cursor": 0, "size": 0, "truncated": False},
            "time": {"created": t, "completed": t + 5},
        }
    )
    traj, steps = convert(data, tmp_path)
    assert steps[1]["source"] == "system" and texts(steps[1]) == "skill body"
    act = steps[-1]["actions"][0]
    assert texts(steps[-1]) == "!sleep 9"
    assert act["error"]["message"] == "Command timed out"
    assert traj["status"] == "completed"


@pytest.mark.parametrize(
    ("export", "run"),
    [
        ("v2_denied", "v2_denied_run"),
        ("v2_background_shell", "run_json"),
        ("v2_model_switch", "v2_model_switch_run"),
    ],
)
def test_run_json_matches_export(export: str, run: str, tmp_path: Path) -> None:
    def shape(steps: list[dict[str, Any]]) -> list[Any]:
        return [
            (
                s.get("stop_reason"),
                s["metrics"]["input_tokens"],
                texts(s),
                [c.get("action_id") for c in s["content"]],
            )
            for s in steps
            if s["source"] == "agent"
        ]

    _, from_export = convert(export, tmp_path)
    run_traj, from_run = convert(run, tmp_path)
    assert shape(from_run) == shape(from_export)
    assert all(step["source"] == "agent" for step in from_run)
    assert run_traj["status"] == "completed"


@pytest.mark.parametrize("fresh", [False, True])
def test_run_json_retry_and_ordering(fresh: bool, tmp_path: Path) -> None:
    events = make_run_events(text="first")
    start, text, finish = events
    retry = {
        "type": "retry",
        "timestamp": start["timestamp"],
        "sessionID": start["sessionID"],
        "messageID": start["part"]["messageID"],
        "attempt": 2,
        "error": {"type": "provider.rate-limit", "message": "Rate limit exceeded", "status": 429},
    }
    if not fresh:
        _, steps = convert([start, retry, text, finish], tmp_path)
        assert steps[0]["metrics"]["retry_count"] == 1
        denied = load_run("v2_denied_run")
        late = next(e for e in denied if e["type"] == "tool_use")
        reordered = [e for e in denied if e is not late] + [late]
        assert convert(reordered, tmp_path)[1] == convert(denied, tmp_path)[1]
    else:
        pre = {**start, "part": {**start["part"], "messageID": "msg_pre"}}
        failed_retry = {**retry, "messageID": "msg_pre"}
        mid = text["part"]["messageID"]
        rest = {
            **text,
            "part": {
                **text["part"],
                "id": f"prt_{mid.removeprefix('msg_')}_text-0",
                "text": " More.",
            },
        }
        _, steps = convert([pre, failed_retry, start, text, finish, rest], tmp_path)
        assert len(steps) == 1
        assert steps[0]["metrics"]["retry_count"] == 1
        assert texts(steps[0]) == "first More."


def test_v1_run_json_error_before_cleanup_and_synthetic(tmp_path: Path) -> None:
    events = load_run("v1_run_json")
    last_start = [e for e in events if e["type"] == "step_start"][-1]
    cleanup = {
        **last_start,
        "type": "text",
        "timestamp": events[-1]["timestamp"] + 5,
        "part": {**last_start["part"], "id": "prt_late", "type": "text", "text": "partial"},
    }
    _, steps = convert([*events, cleanup], tmp_path)
    assert "partial" in texts(steps[-1])

    traj, steps = convert("v1_error_run", tmp_path)
    assert traj["status"] == "failed" and steps[-1]["source"] == "system"

    _, steps = convert("v1_run_json", tmp_path)
    assert steps and all(s["source"] == "agent" for s in steps)
    start_ids = [
        e["part"]["id"]
        for e in load_run("v1_run_json")
        if e.get("type") == "step_start" and "partID" not in e.get("part", {})
    ]
    assert [s["metrics"]["response_id"] for s in steps] == start_ids


def test_run_json_standalone_error(tmp_path: Path) -> None:
    err = {
        "type": "error",
        "timestamp": 1_767_225_600_000,
        "sessionID": "ses_err",
        "error": {"name": "UnknownError", "data": {"message": "boom"}},
    }
    traj, steps = convert([err], tmp_path)
    assert steps[0]["source"] == "system" and traj["status"] == "failed"


def test_model_patch_without_provider_keeps_previous_model(tmp_path: Path) -> None:
    data = make_v2_export()
    second = {**data["messages"][1], "id": "msg_a2", "model": {"id": "other-model"}}
    second["time"] = {"created": 1_767_225_600_052, "completed": 1_767_225_600_058}
    data["messages"].insert(2, second)
    data["info"]["model"] = {"id": "other-model"}
    traj, steps = convert(data, tmp_path)
    assert traj["agent"]["model"] == {"name": "muse-ember-1.1-free", "provider": "opencode"}
    assert steps[-1]["model"] == {"name": "other-model"}


def test_duplicate_call_ids_are_scoped(tmp_path: Path) -> None:
    t = 1_767_225_600_020
    tool = {
        "type": "tool",
        "id": "call_dup",
        "name": "shell",
        "state": {"status": "completed", "input": {"command": "echo 1"}, "output": "1\n"},
        "time": {"created": t, "ran": t + 5, "completed": t + 10},
    }
    data = make_v2_export()
    data["messages"][1]["content"] = [dict(tool), dict(tool)]
    _, steps = convert(data, tmp_path)
    ids = [a["action_id"] for a in actions(steps)]
    assert len(ids) == 2 and len(ids) == len(set(ids))


def test_v2_switch_markers_and_provider_tools(tmp_path: Path) -> None:
    data = make_v2_export()
    first = data["messages"][1]
    t = data["messages"][0]["time"]["created"]
    plan = {"id": "msg_sw", "type": "agent-switched", "agent": "build", "previous": "plan"}
    model = {
        "id": "msg_ms",
        "type": "model-switched",
        "model": first["model"],
        "previous": {"id": "fake-0", "providerID": "fake"},
    }
    data["messages"][1:1] = [{**m, "time": {"created": t}} for m in (plan, model)]
    tool = {
        "type": "tool",
        "id": "call_srv",
        "name": "websearch",
        "executed": True,
        "state": {"status": "completed", "input": {"query": "atif"}, "output": "ok"},
        "time": {"created": t + 15, "ran": t + 40, "completed": t + 45},
    }
    pending = {
        **tool,
        "id": "call_pending",
        "state": {"status": "streaming", "input": '{"pa'},
        "time": {"created": tool["time"]["created"]},
    }
    first["content"] = [tool, pending]
    del first["time"]["streamed"]
    traj, steps = convert(data, tmp_path)
    step = steps[1]
    assert step["extensions"]["ai.opencode"]["agent"] == "build"
    assert step["actions"][0]["executor"] == "provider"
    assert "errored" not in step["actions"][1]
    assert step["metrics"]["duration_ms"] == tool["time"]["ran"] - first["time"]["created"]
    assert traj["agent"]["role"] == "build"


def test_v1_compaction_outcomes_and_retry_part(tmp_path: Path) -> None:
    t = 1_767_225_600_200
    err = {"name": "APIError", "data": {"message": "rate limited", "isRetryable": True}}
    data = make_v1_export()
    comp_user = make_v1_message(
        "msg_cu", "user", [{"type": "compaction", "auto": True}], created=t, summary=True
    )
    summary = make_v1_message(
        "msg_cs",
        "assistant",
        [
            {"type": "retry", "attempt": 2, "error": err, "time": {"created": t + 5}},
            {"type": "step-start"},
            {"type": "text", "text": "summary"},
            {
                "type": "step-finish",
                "reason": "stop",
                "cost": 0.0,
                "tokens": {"input": 5, "output": 2},
            },
        ],
        created=t + 10,
        parentID="msg_cu",
        summary=True,
        error=err,
    )
    data["messages"] += [comp_user, summary]
    traj, steps = convert(data, tmp_path)
    assert steps[-1]["metrics"]["retry_count"] == 2
    assert traj["status"] == "failed"
    del summary["info"]["error"], summary["info"]["time"]["completed"]
    traj, steps = convert(data, tmp_path)
    assert traj["status"] == "running" and "compaction" not in steps[-1]


@pytest.mark.parametrize("name", ["v1_tools", "v2_tools"])
def test_captured_glob_fetch_and_skill(name: str, tmp_path: Path) -> None:
    _, steps = convert(name, tmp_path)
    kinds = {a["name"]: (a.get("canonical") or {}).get("type") for a in actions(steps)}
    assert kinds["glob"] == "file_list"
    assert kinds["webfetch"] == "web_fetch"
    assert kinds["skill"] == "skill_activate"
    if name == "v1_tools":
        assert "todowrite" in kinds


@pytest.mark.parametrize("name", ["v1_agent_switch", "v2_agent_switch"])
def test_captured_agent_switch(name: str, tmp_path: Path) -> None:
    traj, steps = convert(name, tmp_path)
    assert traj["agent"]["role"] == "build"
    agent_steps = [s for s in steps if s["source"] == "agent"]
    assert agent_steps[0].get("extensions", {}).get("ai.opencode", {}).get("agent") in (
        None,
        "plan",
    )
    assert agent_steps[-1]["extensions"]["ai.opencode"]["agent"] == "build"


def test_captured_location_switch(tmp_path: Path) -> None:
    traj, steps = convert("v2_location", tmp_path)
    moved = load_export("v2_location")["info"]["location"]["directory"]
    assert traj["environments"][0]["cwd"] == moved
    assert any(s["source"] == "system" and "environment" in texts(s).lower() for s in steps)


def test_v2_mcp_call_through_execute_is_preserved(tmp_path: Path) -> None:
    source = load_export("v2_mcp")
    nested = [
        call["tool"]
        for message in source["messages"]
        for part in message.get("content") or []
        if part.get("type") == "tool"
        for call in (part.get("state") or {}).get("metadata", {}).get("toolCalls") or []
    ]
    assert "demo.echo" in nested
    _, steps = convert("v2_mcp", tmp_path)
    outputs = [json.dumps(a.get("output")) for a in actions(steps)]
    assert any("echo:hello-mcp" in text for text in outputs)
    execute = [a for a in actions(steps) if a["name"] == "execute"]
    nested_mcp = next(a for a in execute if "tools.demo.echo" in a["arguments"]["code"])
    assert nested_mcp["canonical"]["type"] == "script_exec"
    assert nested_mcp["canonical"]["mcp"] == {"server_name": "demo", "tool_name": "echo"}
    search = next(a for a in execute if "search(" in a["arguments"]["code"])
    assert "mcp" not in search["canonical"]


def test_captured_mcp_call_is_preserved(tmp_path: Path) -> None:
    _, steps = convert("v1_mcp", tmp_path)
    (action,) = [a for a in actions(steps) if a["name"] == "demo_echo"]
    assert action["arguments"] == {"text": "hello-mcp"}
    assert "echo:hello-mcp" in json.dumps(action.get("output"))
    assert "mcp" not in action.get("canonical", {})


def test_captured_question_is_cancelled(tmp_path: Path) -> None:
    _, steps = convert("v2_question", tmp_path)
    (action,) = [a for a in actions(steps) if a["name"] == "question"]
    assert action["canonical"]["type"] == "elicitation"
    assert "cannot ask the user questions" in action["error"]["message"]


def test_run_json_background_wait_and_late_error(tmp_path: Path) -> None:
    events = make_run_events()
    tail = {"timestamp": events[-1]["timestamp"] + 1, "sessionID": events[0]["sessionID"]}
    wait = {"type": "background_wait", **tail, "jobs": []}
    err = {"type": "error", **tail, "error": {"type": "unknown", "message": "lost"}}
    traj, steps = convert([*events, wait, err], tmp_path)
    assert steps[-1]["source"] == "system" and texts(steps[-1]) == "lost"
    assert traj["status"] == "failed"


def test_seeded_fuzz_determinism_and_invariants(tmp_path: Path) -> None:
    rng = random.Random(20261228)
    translated = 0
    base_v2 = load_export("minimal")
    base_v1 = load_export("v1_legacy")
    base_run = load_run("run_json")

    for i in range(60):
        mode = i % 3
        if mode == 0:
            raw = copy.deepcopy(base_v2)
            raw["info"]["id"] = f"ses_fz_{i}"
            msg = raw["messages"][1]
            msg["tokens"] = {"input": rng.randint(0, 20), "output": rng.randint(0, 8)}
            if rng.random() > 0.5:
                msg["finish"] = rng.choice(["stop", "tool-calls", "error", None])
            if rng.random() > 0.7:
                msg["error"] = {"type": "aborted", "message": "fuzz"}
        elif mode == 1:
            raw = copy.deepcopy(base_v1)
            raw["info"]["id"] = f"ses_fz_{i}"
            assistant = next(m for m in raw["messages"] if m["info"]["role"] == "assistant")
            assistant["info"]["tokens"] = {"input": rng.randint(0, 12), "output": rng.randint(0, 6)}
            if rng.random() > 0.6:
                assistant["parts"].append({"type": "retry", "attempt": rng.randint(0, 3)})
        else:
            raw = copy.deepcopy(base_run)
            for ev in raw:
                ev["sessionID"] = f"ses_fz_{i}"
                ev["timestamp"] = ev["timestamp"] + rng.randint(-50, 50)
        events = translate_opencode_to_atif_events(raw)
        assert events == translate_opencode_to_atif_events(raw)
        if not events:
            continue
        records = validate(events, tmp_path)
        translated += 1
        for rec in records:
            step = rec.get("step") or {}
            start, end = step.get("start_time"), step.get("end_time")
            if start and end:
                s_dt, e_dt = parse_iso_time(start), parse_iso_time(end)
                assert s_dt is not None and e_dt is not None and s_dt <= e_dt
    assert translated >= 40


def test_consolidation_shared_event_ids_keep_native_fork_steps(tmp_path: Path) -> None:
    ts = "2026-12-29T00:00:00Z"

    def _ev(tid: str, eid: str, **payload: Any) -> dict[str, Any]:
        return {
            "type": "event",
            "session_id": "ses_p",
            "trajectory_id": tid,
            "event": {"event_id": eid, "timestamp": ts, **payload},
        }

    events = [
        _ev("ses_p", "ev-1", trajectory={"agent": {"name": "opencode"}}),
        _ev("ses_p", "ev-2", step={"source": "user", "content": [{"type": "text", "text": "p"}]}),
        _ev("ses_p", "ev-end", trajectory={"status": "completed"}),
        _ev(
            "ses_c",
            "ev-0",
            trajectory={
                "agent": {"name": "opencode"},
                "parent_trajectory_id": "ses_p",
                "parent_reason": "fork",
            },
        ),
        _ev(
            "ses_c",
            "ev-1",
            step={
                "source": "user",
                "content": [{"type": "text", "text": "c1"}],
                "original_trajectory_id": "ses_p",
                "original_trajectory_reason": "fork",
            },
        ),
        _ev("ses_c", "ev-2", step={"source": "agent", "content": [{"type": "text", "text": "c2"}]}),
        _ev("ses_c", "ev-end", trajectory={"status": "completed"}),
    ]
    records = validate(events, tmp_path)
    child_steps = [
        r["step"] for r in records if r["type"] == "step" and r["trajectory_id"] == "ses_c"
    ]
    assert child_steps[0].get("original_trajectory_id") == "ses_p"
    assert "original_trajectory_id" not in child_steps[1]


def test_fork_boundary_and_unattributed_cost_exclude_copied_prefix(tmp_path: Path) -> None:
    data = load_export("v2_fork")
    data["info"]["fork"]["boundary"] = {"type": "through", "messageID": data["messages"][0]["id"]}
    data["messages"][0]["cost"] = 0.05
    t_last = max(m["time"].get("completed", m["time"]["created"]) for m in data["messages"])
    data["messages"].append(
        {
            "id": "msg_native_2",
            "type": "assistant",
            "model": {"id": "m", "providerID": "p"},
            "content": [{"type": "text", "text": "native"}],
            "cost": 0.02,
            "time": {"created": t_last + 10, "completed": t_last + 20},
        }
    )
    data["info"]["cost"] = 0.10
    traj, steps = convert(data, tmp_path)
    assert steps[0].get("original_trajectory_reason") == "fork"
    native = next(s for s in steps if "native" in texts(s))
    assert "original_trajectory_id" not in native
    assert traj["extensions"]["ai.opencode"]["unattributed_cost_usd"] == pytest.approx(0.08)

    # Without fork.boundary, ULID-suffixed copies still match while short msg_native_2 stays native.
    del data["info"]["fork"]["boundary"]
    traj2, steps2 = convert(data, tmp_path)
    assert steps2[0].get("original_trajectory_reason") == "fork"
    native2 = next(s for s in steps2 if "native" in texts(s))
    assert "original_trajectory_id" not in native2
    assert traj2["extensions"]["ai.opencode"]["unattributed_cost_usd"] == pytest.approx(0.08)


def test_run_message_ignores_non_text_and_unicode_digit_and_pulls_start_earlier(
    tmp_path: Path,
) -> None:
    start, text, finish = make_run_events()
    mid = text["part"]["messageID"]
    stem = mid.removeprefix("msg_")
    sup = {
        **text,
        "timestamp": text["timestamp"] + 1,
        "part": {**text["part"], "id": f"prt_{stem}_text-\u00b2", "text": " sup"},
    }
    r1 = {
        **text,
        "type": "reasoning",
        "timestamp": text["timestamp"] + 2,
        "part": {"id": f"prt_{stem}_r1", "type": "reasoning", "text": "r1", "messageID": mid},
    }
    r2 = {
        **text,
        "type": "reasoning",
        "timestamp": text["timestamp"] + 3,
        "part": {
            "id": f"prt_{stem}_reasoning-0",
            "type": "reasoning",
            "text": "r2",
            "messageID": mid,
        },
    }
    # Put step_start AFTER text so its earlier timestamp must pull msg.start back.
    late_start = {**start, "timestamp": text["timestamp"] - 500}
    _, steps = convert([text, sup, r1, r2, late_start, finish], tmp_path)
    assert len(steps) == 1
    assert "sup" in texts(steps[0])
    reasoning = [c["reasoning"]["text"] for c in steps[0]["content"] if "reasoning" in c]
    assert reasoning == ["r1\nr2"]
    assert parse_iso_time(steps[0]["start_time"]) == parse_iso_time(late_start["timestamp"])


def test_multi_payload_forwards_session_id_option() -> None:
    raw = fixture("rich_session").read_bytes().rstrip() + b"\n" + fixture("v2_child").read_bytes()
    opts = adapters.ConvertOptions(session_id="override-sid")
    events = list(adapters.get_adapter("opencode").iter_events(io.BytesIO(raw), options=opts))
    assert events
    assert {e["session_id"] for e in events} == {"override-sid"}


@pytest.mark.parametrize(
    ("name", "expected_schema"),
    [
        ("run_json", "v2"),
        ("v2_denied_run", "v2"),
        ("v2_error_run", "v2"),
        ("v1_run_json", "v1"),
        ("v1_error_run", "v1"),
        ("v2_model_switch_run", "unknown"),
    ],
)
def test_run_log_provenance_schema_and_source(
    name: str, expected_schema: str, tmp_path: Path
) -> None:
    traj, _ = convert(name, tmp_path)
    ext = traj["extensions"]["ai.opencode"]
    assert ext["schema_version"] == expected_schema
    assert ext["source"] == "run_log"


def test_fork_exact_second_timestamp_boundary(tmp_path: Path) -> None:
    # Exact-second ISO strings omit ".000" ("...07Z" vs "...07.500Z"); compare datetimes.
    t_exact = 1_798_542_007_000
    t_half = 1_798_542_007_500
    # Case A: fork created on exact second, native post-fork steps at +500ms must stay native.
    data_a = make_v2_export(
        [
            {"id": "msg_u_post", "type": "user", "text": "after", "time": {"created": t_half}},
            {
                "id": "msg_a_post",
                "type": "assistant",
                "agent": "build",
                "model": {"id": "m", "providerID": "p"},
                "content": [{"type": "text", "text": "reply"}],
                "finish": "stop",
                "tokens": {"input": 5, "output": 2},
                "cost": 0.05,
                "time": {"created": t_half + 100, "completed": t_half + 200},
            },
        ],
        info={
            "fork": {"sessionID": "ses_origin"},
            "cost": 0.05,
            "time": {"created": t_exact, "updated": t_half + 200},
        },
    )
    traj_a, steps_a = convert(data_a, tmp_path)
    assert all("original_trajectory_id" not in s for s in steps_a)
    assert "unattributed_cost_usd" not in traj_a["extensions"]["ai.opencode"]

    # Case B: copied step on exact second before fork at +500ms must be marked copied.
    data_b = make_v2_export(
        [
            {"id": "msg_u_pre", "type": "user", "text": "before", "time": {"created": t_exact}},
            {
                "id": "msg_u_post",
                "type": "user",
                "text": "after",
                "time": {"created": t_half + 100},
            },
        ],
        info={
            "fork": {"sessionID": "ses_origin"},
            "time": {"created": t_half, "updated": t_half + 100},
        },
    )
    _, steps_b = convert(data_b, tmp_path)
    assert steps_b[0].get("original_trajectory_id") == "ses_origin"
    assert steps_b[0].get("original_trajectory_reason") == "fork"
    assert "original_trajectory_id" not in steps_b[1]

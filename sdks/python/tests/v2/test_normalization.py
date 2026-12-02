"""Unit tests for ``atif.normalization`` (protocol, chain, folding, and pure helpers)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import atif
from atif.normalization import (
    ActionNormalizer,
    ActionNormalizerChain,
    NoopActionNormalizer,
    fold_tool_name,
    normalize_action,
    normalize_document_actions,
    normalize_trajectory_actions,
)
from atif.v2.canonical_actions import (
    CanonicalAction,
    CanonicalFileRead,
    CanonicalMultiAction,
    CanonicalShellCommand,
)
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps
from atif.v2.models import (
    Action,
    AgentMetadata,
    ContentPart,
    DocumentMeta,
    ExtensionPayload,
    Session,
    Step,
    Trajectory,
)
from atif.v2.records import ExtensionRecord, SessionRecord, UnknownRecord


class _BashNormalizer:
    """Test normalizer returning a ``CanonicalAction`` with ``type`` intentionally omitted."""

    def __init__(self, *, shared_result: CanonicalAction | None = None) -> None:
        self._shared = shared_result

    def normalize(self, action: Action) -> CanonicalAction | None:
        if fold_tool_name(action.name) == "run_bash":
            if self._shared is not None:
                return self._shared
            cmd = (action.arguments or {}).get("command", "")
            return CanonicalAction(shell_command=CanonicalShellCommand(command=cmd))
        return None


class _ReadFileNormalizer:
    def normalize(self, action: Action) -> CanonicalAction | None:
        if fold_tool_name(action.name) == "read_file":
            path = (action.arguments or {}).get("path", "")
            return CanonicalAction(file_read=CanonicalFileRead(path=path))
        return None


class _MultiOmittedTypeNormalizer:
    def normalize(self, action: Action) -> CanonicalAction | None:
        if action.name == "batch":
            return CanonicalAction(
                multi=CanonicalMultiAction(
                    actions=[
                        CanonicalAction(shell_command=CanonicalShellCommand(command="ls")),
                        CanonicalAction(file_read=CanonicalFileRead(path="a.py")),
                    ]
                )
            )
        return None


class _MutatingNoneNormalizer:
    """Adversarial normalizer that attempts to mutate its input before returning ``None``."""

    def normalize(self, action: Action) -> CanonicalAction | None:
        action.name = "CORRUPTED"
        if action.arguments is not None:
            action.arguments["injected"] = True
        return None


def test_fold_tool_name_deterministic_and_unicode_safe() -> None:
    """``fold_tool_name`` performs NFKC + strip + casefold + separator collapsing."""
    assert fold_tool_name("Read-File") == "read_file"
    assert fold_tool_name("  read__file  ") == "read_file"
    assert fold_tool_name("file.read") == "file_read"
    assert fold_tool_name("mcp:server/read\\file") == "mcp_server_read_file"
    assert fold_tool_name("SHELL   COMMAND") == "shell_command"
    assert fold_tool_name("Straße-Tool") == "strasse_tool"
    assert fold_tool_name("Café/Run") == "café_run"
    assert fold_tool_name("Ｒｅａｄ-Ｆｉｌｅ") == "read_file"
    assert fold_tool_name("___---...") == ""
    assert fold_tool_name("") == ""

    for sample in ("Read-File", "mcp:srv/tool", "Straße", "Ｒｅａｄ.Ｆｉｌｅ", ""):
        once = fold_tool_name(sample)
        assert fold_tool_name(once) == once

    bad_name: Any = 123
    with pytest.raises(TypeError, match="Expected str"):
        fold_tool_name(bad_name)


def test_protocol_noop_and_chain_semantics() -> None:
    """``ActionNormalizer`` is runtime-checkable; ``Noop`` and ``Chain`` work cleanly."""
    noop = NoopActionNormalizer()
    bash = _BashNormalizer()
    read = _ReadFileNormalizer()
    assert isinstance(noop, ActionNormalizer)
    assert isinstance(bash, ActionNormalizer)

    source_list: list[ActionNormalizer] = [noop, bash, read]
    chain = ActionNormalizerChain(source_list)
    assert isinstance(chain, ActionNormalizer)
    # Mutating caller's list does not alter the chain.
    source_list.clear()
    assert len(chain.normalizers) == 3

    act_bash = Action(action_id="a1", name="Run-Bash", arguments={"command": "echo hi"})
    act_read = Action(action_id="a2", name="read.file", arguments={"path": "x.py"})
    act_other = Action(action_id="a3", name="unknown_tool", arguments={})

    assert noop.normalize(act_bash) is None
    res_bash = chain.normalize(act_bash)
    assert res_bash is not None and res_bash.shell_command is not None
    assert res_bash.shell_command.command == "echo hi"

    res_read = chain.normalize(act_read)
    assert res_read is not None and res_read.file_read is not None
    assert res_read.file_read.path == "x.py"

    assert chain.normalize(act_other) is None

    bad_items: Any = [object()]
    with pytest.raises(TypeError, match="Expected ActionNormalizer"):
        ActionNormalizerChain(bad_items)


def test_chain_rejects_bad_return_type() -> None:
    class _BadNormalizer:
        def normalize(self, action: Action) -> Any:
            return {"type": "shell_command"}

    chain = ActionNormalizerChain([_BadNormalizer()])
    act = Action(action_id="a1", name="x")
    with pytest.raises(TypeError, match="must return CanonicalAction or None"):
        chain.normalize(act)
    with pytest.raises(TypeError, match="must return CanonicalAction or None"):
        normalize_action(act, _BadNormalizer())


def test_normalize_action_infers_type_respects_overwrite_and_is_pure() -> None:
    """``normalize_action`` infers ``type``, avoids aliasing, and preserves extras."""
    shared_canonical = CanonicalAction(shell_command=CanonicalShellCommand(command="pwd"))
    normalizer = _BashNormalizer(shared_result=shared_canonical)

    original = Action(
        action_id="a1",
        name="run-bash",
        arguments={"command": "pwd", "nested": {"k": 1}},
        output=[ContentPart(type="text", text="/app\n")],
        future_flag="keep-me",  # type: ignore[call-arg]
    )

    out1 = normalize_action(original, normalizer)
    out2 = normalize_action(original, normalizer)

    # Caller input never mutated.
    assert original.canonical is None
    assert original.model_extra == {"future_flag": "keep-me"}

    # CanonicalAction.type inferred and unaliased from normalizer's shared instance.
    assert out1.canonical is not None
    assert out1.canonical.type == "shell_command"
    assert out1.canonical is not shared_canonical
    assert out1.canonical is not out2.canonical
    assert out1.arguments is not original.arguments
    assert out1.arguments is not None and original.arguments is not None
    assert out1.arguments["nested"] is not original.arguments["nested"]
    assert out1.model_extra == {"future_flag": "keep-me"}
    assert out1.name == "run-bash"

    # Mutating returned object does not affect caller or shared_canonical.
    out1.arguments["nested"]["k"] = 999
    assert original.arguments["nested"]["k"] == 1

    # overwrite=False (default) preserves existing canonical; overwrite=True replaces it.
    existing = Action(
        action_id="a2",
        name="run-bash",
        arguments={"command": "new-cmd"},
        canonical=CanonicalAction(
            type="file_read", file_read=CanonicalFileRead(path="existing.txt")
        ),
    )
    kept = normalize_action(existing, _BashNormalizer(), overwrite=False)
    assert kept.canonical is not None and kept.canonical.type == "file_read"

    replaced = normalize_action(existing, _BashNormalizer(), overwrite=True)
    assert replaced.canonical is not None and replaced.canonical.type == "shell_command"
    assert replaced.canonical.shell_command is not None
    assert replaced.canonical.shell_command.command == "new-cmd"

    # Nested multi.actions also have `type` inferred.
    batch_action = Action(action_id="a3", name="batch")
    norm_batch = normalize_action(batch_action, _MultiOmittedTypeNormalizer())
    assert norm_batch.canonical is not None
    assert norm_batch.canonical.type == "multi"
    assert norm_batch.canonical.multi is not None
    assert norm_batch.canonical.multi.actions is not None
    assert [child.type for child in norm_batch.canonical.multi.actions] == [
        "shell_command",
        "file_read",
    ]

    # Adversarial mutating normalizer returning None cannot corrupt original or output.
    safe_out = normalize_action(original, _MutatingNoneNormalizer())
    assert original.name == "run-bash"
    assert "injected" not in original.arguments
    assert safe_out.name == "run-bash"
    assert safe_out.arguments is not None and "injected" not in safe_out.arguments


def test_normalize_trajectory_and_document_preserve_envelopes_order_and_fields_set() -> None:
    """``normalize_trajectory_actions`` and ``normalize_document_actions`` preserve metadata."""
    step1 = Step(
        step_id=1,
        source="user",
        content=[ContentPart(type="text", text="hi")],
    )
    step2 = Step(
        step_id=2,
        source="agent",
        content=[ContentPart(type="action", action_id="c1")],
        actions=[Action(action_id="c1", name="run_bash", arguments={"command": "ls"})],
    )
    entry = TrajectoryWithSteps(
        session_id="s1",
        trajectory_id="t1",
        trajectory=Trajectory(agent=AgentMetadata(name="demo"), custom_t="tv"),  # type: ignore[call-arg]
        steps=[step1, step2],
    )
    entry._record_extra = {"env_traj_extra": 1}
    entry._register_step_envelope(step1, session_id=None, extra={"step_env": "s1"})
    entry._register_step_envelope(step2, session_id="s1", extra={"step_env": "s2"})

    norm_entry = normalize_trajectory_actions(entry, _BashNormalizer())
    assert entry.steps[1].actions[0].canonical is None
    assert norm_entry.steps[1].actions[0].canonical is not None
    assert norm_entry.steps[1].actions[0].canonical.type == "shell_command"
    assert "actions" not in norm_entry.steps[0].model_fields_set
    assert norm_entry._record_extra == {"env_traj_extra": 1}
    assert norm_entry._record_extra is not entry._record_extra
    assert norm_entry._logical_step_envelopes() == [
        (None, {"step_env": "s1"}),
        ("s1", {"step_env": "s2"}),
    ]

    sess = SessionRecord(session_id="s1", session=Session(title="demo"))
    ext = ExtensionRecord(
        trajectory_id="t1",
        extension=ExtensionPayload(namespace="com.example.note", data={"x": [1, 2]}),
    )
    unk = UnknownRecord(type="future_rec", payload={"z": 3})  # type: ignore[call-arg]
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        sessions=[sess],
        trajectories=[entry],
        extensions=[ext],
        unknown_records=[unk],
    )
    doc._origin = Path("/virtual/test.atif.jsonl")
    doc._meta_extra = {"meta_env": True}
    doc._record_order = [
        ("session", sess),
        ("trajectory", entry),
        ("step", (entry, step1)),
        ("extension", ext),
        ("step", (entry, step2)),
        ("unknown", unk),
    ]

    norm_doc = normalize_document_actions(doc, _BashNormalizer())
    assert norm_doc._origin == Path("/virtual/test.atif.jsonl")
    assert norm_doc._meta_extra == {"meta_env": True}
    assert norm_doc._meta_extra is not doc._meta_extra
    assert norm_doc._logical_record_order() == doc._logical_record_order()
    assert norm_doc.extensions[0].extension.data is not ext.extension.data
    assert norm_doc.trajectories[0].steps[1].actions[0].canonical is not None
    assert norm_doc.trajectories[0].steps[1].actions[0].canonical.type == "shell_command"
    assert doc.trajectories[0].steps[1].actions[0].canonical is None

    # Top-level lazy facade matches direct imports.
    assert atif.normalize_action is normalize_action
    assert atif.normalize_trajectory_actions is normalize_trajectory_actions
    assert atif.normalize_document_actions is normalize_document_actions
    assert atif.fold_tool_name is fold_tool_name
    assert atif.ActionNormalizerChain is ActionNormalizerChain
    assert atif.NoopActionNormalizer is NoopActionNormalizer


def test_normalize_type_checks() -> None:
    noop = NoopActionNormalizer()
    bad_obj: Any = "not-an-action"
    bad_norm: Any = object()
    with pytest.raises(TypeError, match="Expected Action"):
        normalize_action(bad_obj, noop)
    with pytest.raises(TypeError, match="Expected ActionNormalizer"):
        normalize_action(Action(action_id="a1", name="x"), bad_norm)
    with pytest.raises(TypeError, match="Expected TrajectoryWithSteps"):
        normalize_trajectory_actions(bad_obj, noop)
    with pytest.raises(TypeError, match="Expected AtifTrajectoriesDocument"):
        normalize_document_actions(bad_obj, noop)

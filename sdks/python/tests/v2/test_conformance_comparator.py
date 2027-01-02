"""Unit tests for the shared Semantic Conformance Comparator in ``tests/v2/_conformance.py``."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tests.v2._conformance import (
    OPAQUE_OBJECT_KEYS,
    assert_trajectories_semantically_equal,
    compare_trajectories_documents,
    optional_session_ids_for_events_input,
    optional_session_ids_for_trajectories_input,
    pinned_trajectory_ids_for_events_input,
    semantic_value_equal,
)


def _base_doc() -> list[dict[str, Any]]:
    return [
        {
            "type": "meta",
            "meta": {
                "schema_version": "ATIF-v2.0",
                "document_type": "trajectories",
                "create_time": "2026-10-30T18:00:07Z",
                "manifest": {
                    "sessions": [
                        {
                            "type": "session",
                            "session_id": "s1",
                            "session": {
                                "start_time": "2026-10-30T18:00:01Z",
                                "end_time": "2026-10-30T18:00:06Z",
                            },
                        }
                    ],
                    "trajectories": [
                        {
                            "type": "trajectory",
                            "session_id": "s1",
                            "trajectory_id": "t1",
                            "trajectory": {
                                "agent": {"name": "demo", "model": {"name": "m1"}},
                                "status": "completed",
                                "step_count": 2,
                                "first_step_id": 1,
                                "start_time": "2026-10-30T18:00:01Z",
                                "end_time": "2026-10-30T18:00:04Z",
                            },
                        },
                        {
                            "type": "trajectory",
                            "session_id": "s1",
                            "trajectory_id": "t1#retry-1",
                            "trajectory": {
                                "parent_trajectory_id": "t1",
                                "parent_reason": "retry",
                                "parent_step_id": 1,
                                "parent_steps_excluded": True,
                                "agent": {"name": "demo", "model": {"name": "m1"}},
                                "status": "cancelled",
                                "step_count": 1,
                                "first_step_id": 2,
                                "start_time": "2026-10-30T18:00:05Z",
                                "end_time": "2026-10-30T18:00:06Z",
                            },
                        },
                    ],
                },
            },
        },
        {
            "type": "session",
            "session_id": "s1",
            "session": {
                "start_time": "2026-10-30T18:00:01Z",
                "end_time": "2026-10-30T18:00:06Z",
            },
        },
        {
            "type": "trajectory",
            "session_id": "s1",
            "trajectory_id": "t1",
            "trajectory": {
                "ancestor_trajectory_ids": [],
                "child_trajectory_ids": ["t1#retry-1"],
                "trajectory_depth": 0,
                "status": "completed",
                "start_time": "2026-10-30T18:00:01Z",
                "end_time": "2026-10-30T18:00:04Z",
                "step_count": 2,
                "first_step_id": 1,
                "agent": {
                    "name": "demo",
                    "version": "1.0",
                    "model": {"name": "m1", "provider": "p1"},
                    "tools": [{"name": "Bash"}],
                },
                "final_metrics": {
                    "total_input_tokens": 100,
                    "total_output_tokens": 20,
                    "total_cost_usd": 0.3,
                    "total_steps": 2,
                    "total_llm_calls": 1,
                    "total_duration_ms": 3000.0,
                },
            },
        },
        {
            "type": "step",
            "session_id": "s1",
            "trajectory_id": "t1",
            "step": {
                "step_id": 1,
                "source": "user",
                "start_time": "2026-10-30T18:00:01Z",
                "end_time": "2026-10-30T18:00:01Z",
                "content": [{"type": "text", "text": "hello"}],
            },
        },
        {
            "type": "step",
            "session_id": "s1",
            "trajectory_id": "t1",
            "step": {
                "step_id": 2,
                "source": "agent",
                "start_time": "2026-10-30T18:00:02Z",
                "end_time": "2026-10-30T18:00:04Z",
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "completed",
                "metrics": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cost_usd": 0.3,
                },
            },
        },
        {
            "type": "trajectory",
            "session_id": "s1",
            "trajectory_id": "t1#retry-1",
            "trajectory": {
                "parent_trajectory_id": "t1",
                "parent_reason": "retry",
                "parent_step_id": 1,
                "parent_steps_excluded": True,
                "ancestor_trajectory_ids": ["t1"],
                "trajectory_depth": 1,
                "status": "cancelled",
                "start_time": "2026-10-30T18:00:05Z",
                "end_time": "2026-10-30T18:00:06Z",
                "step_count": 1,
                "first_step_id": 2,
                "agent": {
                    "name": "demo",
                    "version": "1.0",
                    "model": {"name": "m1", "provider": "p1"},
                },
            },
        },
        {
            "type": "step",
            "session_id": "s1",
            "trajectory_id": "t1#retry-1",
            "step": {
                "step_id": 2,
                "source": "agent",
                "start_time": "2026-10-30T18:00:05Z",
                "end_time": "2026-10-30T18:00:06Z",
                "content": [{"type": "text", "text": "oops"}],
                "stop_reason": "cancelled",
            },
        },
        {
            "type": "extension",
            "session_id": "s1",
            "trajectory_id": "t1",
            "extension": {"namespace": "com.example.a", "data": {"n": 1}},
        },
        {
            "type": "extension",
            "session_id": "s1",
            "trajectory_id": "t1",
            "extension": {"namespace": "com.example.b", "data": {"n": 2}},
        },
    ]


def test_semantic_value_primitives_floats_timestamps_and_opaque_keys() -> None:
    """Verify float ULP tolerance, int64 precision, bool strictness, timestamps, and opaque keys."""
    assert semantic_value_equal({"a": 1, "b": 0.1 + 0.2}, {"b": 0.3, "a": 1})
    assert semantic_value_equal({"x": 5000.0}, {"x": 5000})
    assert semantic_value_equal({"x": 1.0 + 1e-12}, {"x": 1.0})
    assert not semantic_value_equal({"x": 0.0023}, {"x": 0.0024})

    # Exact int64 equality (never rounded through float).
    assert semantic_value_equal({"n": 9223372036854775807}, {"n": 9223372036854775807})
    assert not semantic_value_equal({"n": 9223372036854775807}, {"n": 9223372036854775806})

    # bool strictly distinct from int/float.
    assert not semantic_value_equal({"flag": True}, {"flag": 1})
    assert not semantic_value_equal({"flag": False}, {"flag": 0})
    assert not semantic_value_equal({"flag": False}, {"flag": 0.0})

    # RFC 3339 UTC-instant equivalence across fractional seconds, offsets, and leap seconds.
    assert semantic_value_equal(
        {"start_time": "2026-10-30T18:00:01.000Z"},
        {"start_time": "2026-10-30T18:00:01Z"},
    )
    assert semantic_value_equal(
        {"end_time": "2026-10-30T13:00:01.5-05:00"},
        {"end_time": "2026-10-30T18:00:01.500000+00:00"},
    )
    assert semantic_value_equal(
        {"timestamp": "2026-12-31T23:59:60Z"},
        {"timestamp": "2026-12-31T23:59:60.000+00:00"},
    )
    assert not semantic_value_equal(
        {"timestamp": "2026-12-31T23:59:60Z"},
        {"timestamp": "2027-01-01T00:00:00Z"},
    )
    assert not semantic_value_equal(
        {"expire_time": "2026-10-30T18:00:01.001Z"},
        {"expire_time": "2026-10-30T18:00:01.000Z"},
    )
    assert semantic_value_equal(
        {"decision_time": "2026-10-30T13:00:01-05:00"},
        {"decision_time": "2026-10-30T18:00:01Z"},
    )

    # Absent optional empty array equals [] outside opaque keys, never inside opaque keys.
    assert semantic_value_equal({"ancestor_trajectory_ids": []}, {})
    assert not semantic_value_equal(
        {"ancestor_trajectory_ids": []}, {}, absent_equals_empty_list=False
    )
    for opaque_key in sorted(OPAQUE_OBJECT_KEYS):
        assert not semantic_value_equal(
            {opaque_key: {"items": []}},
            {opaque_key: {}},
        ), opaque_key
        assert not semantic_value_equal(
            {opaque_key: {"timestamp": "2026-10-30T18:00:01.000Z"}},
            {opaque_key: {"timestamp": "2026-10-30T18:00:01Z"}},
        ), opaque_key


def test_valid_variations_pass_semantic_comparator() -> None:
    """Reordered wire records, timestamp/float variants, manifests, and optional sessions pass."""
    expected = _base_doc()
    actual = copy.deepcopy(expected)

    # Interleave steps across trajectories and swap distinct extension namespaces (all wire-valid).
    meta, sess, t1, t1_s1, t1_s2, child, child_s2, ext_a, ext_b = actual
    reordered = [meta, sess, ext_b, t1, t1_s1, child, child_s2, t1_s2, ext_a]

    # Timestamp formatting differences (.000Z / +00:00 / offset) and 1e-12 float ULP diff.
    reordered[0]["meta"]["create_time"] = "2026-10-30T19:00:00Z"
    reordered[0]["meta"]["extensions"] = {
        "com.harborframework.adapter": {"name": "a", "version": "1"}
    }
    t1["trajectory"]["start_time"] = "2026-10-30T13:00:01-05:00"
    t1["trajectory"]["end_time"] = "2026-10-30T18:00:04.000+00:00"
    t1["trajectory"]["final_metrics"]["total_cost_usd"] = 0.1 + 0.2
    t1["trajectory"].pop("ancestor_trajectory_ids")  # absent == []

    # Alternative valid manifest preview subset (different fields, still consistent, no catalogs).
    reordered[0]["meta"]["manifest"]["trajectories"][0]["trajectory"] = {
        "agent": {"name": "demo", "version": "1.0"},
        "status": "completed",
        "final_metrics": {
            "total_input_tokens": 100,
            "total_output_tokens": 20,
            "total_cost_usd": 0.3,
            "total_steps": 2,
            "total_llm_calls": 1,
            "total_duration_ms": 3000.0,
        },
    }

    assert_trajectories_semantically_equal(reordered, expected, ignore_create_time=True)

    # Omitting meta.manifest completely is also valid.
    no_manifest = copy.deepcopy(expected)
    no_manifest[0]["meta"].pop("manifest")
    assert_trajectories_semantically_equal(no_manifest, expected)

    # Omitting an optional SessionRecord passes when s1 is marked optional.
    no_session = [r for r in copy.deepcopy(expected) if r["type"] != "session"]
    no_session[0]["meta"]["manifest"].pop("sessions", None)
    assert_trajectories_semantically_equal(no_session, expected, optional_session_ids={"s1"})

    # Helper derives optional session IDs from an input lacking explicit session rows.
    input_without_session = [r for r in expected if r["type"] != "session"]
    assert optional_session_ids_for_trajectories_input(input_without_session, expected) == {"s1"}
    assert optional_session_ids_for_trajectories_input(expected, expected) == set()


def test_real_mismatches_fail_semantic_comparator() -> None:
    """Broken wire order, manifest contradictions/catalogs, bad tokens, and missing session fail."""
    expected = _base_doc()

    # 1. Broken wire order: step before trajectory.
    bad_step_order = copy.deepcopy(expected)
    bad_step_order[2], bad_step_order[3] = bad_step_order[3], bad_step_order[2]
    errs = compare_trajectories_documents(bad_step_order, expected)
    assert errs and any("appeared before its trajectory" in e for e in errs)

    # 2. Broken wire order: session after trajectory.
    bad_sess_order = copy.deepcopy(expected)
    bad_sess_order[1], bad_sess_order[2] = bad_sess_order[2], bad_sess_order[1]
    errs = compare_trajectories_documents(bad_sess_order, expected)
    assert errs and any("after a trajectory" in e for e in errs)

    # 3. Broken wire order: Delta child before parent.
    bad_delta_order = copy.deepcopy(expected)
    meta, sess, t1, t1_s1, t1_s2, child, child_s2, ext_a, ext_b = bad_delta_order
    errs = compare_trajectories_documents(
        [meta, sess, child, child_s2, t1, t1_s1, t1_s2, ext_a, ext_b], expected
    )
    assert errs and any("Delta trajectory" in e for e in errs)

    # 4. Manifest disagrees with body status.
    bad_manifest = copy.deepcopy(expected)
    bad_manifest[0]["meta"]["manifest"]["trajectories"][0]["trajectory"]["status"] = "failed"
    errs = compare_trajectories_documents(bad_manifest, expected)
    assert errs and any("status" in e for e in errs)

    # 5. Manifest references nonexistent trajectory.
    ghost_manifest = copy.deepcopy(expected)
    ghost_manifest[0]["meta"]["manifest"]["trajectories"].append(
        {"type": "trajectory", "trajectory_id": "ghost", "trajectory": {"status": "completed"}}
    )
    errs = compare_trajectories_documents(ghost_manifest, expected)
    assert errs and any("ghost" in e for e in errs)

    # 6. Manifest includes forbidden large catalog (`agent.tools`).
    catalog_manifest = copy.deepcopy(expected)
    catalog_manifest[0]["meta"]["manifest"]["trajectories"][0]["trajectory"]["agent"]["tools"] = [
        {"name": "Bash"}
    ]
    errs = compare_trajectories_documents(catalog_manifest, expected)
    assert errs and any("large catalog" in e for e in errs)

    # 7. Wrong integer token count.
    bad_tokens = copy.deepcopy(expected)
    bad_tokens[2]["trajectory"]["final_metrics"]["total_input_tokens"] = 101
    errs = compare_trajectories_documents(bad_tokens, expected)
    assert errs and any("total_input_tokens" in e for e in errs)

    # 8. Missing required SessionRecord (not in optional_session_ids).
    missing_session = [r for r in copy.deepcopy(expected) if r["type"] != "session"]
    missing_session[0]["meta"]["manifest"].pop("sessions", None)
    errs = compare_trajectories_documents(missing_session, expected)
    assert errs and any("missing required SessionRecord" in e for e in errs)

    # 9. Emitted optional SessionRecord with wrong end_time still fails.
    bad_opt_session = copy.deepcopy(expected)
    bad_opt_session[1]["session"]["end_time"] = "2026-10-30T19:00:00Z"
    bad_opt_session[0]["meta"]["manifest"]["sessions"][0]["session"]["end_time"] = (
        "2026-10-30T19:00:00Z"
    )
    with pytest.raises(AssertionError, match="timestamp instant mismatch"):
        assert_trajectories_semantically_equal(
            bad_opt_session, expected, optional_session_ids={"s1"}
        )


def _replace_str_tree(obj: Any, old: str, new: str) -> Any:
    if isinstance(obj, str):
        return new if obj == old else obj
    if isinstance(obj, list):
        return [_replace_str_tree(x, old, new) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_str_tree(v, old, new) for k, v in obj.items()}
    return obj


def test_alpha_equivalence_generated_branch_ids_and_inconsistent_pointers() -> None:
    """Generated branch IDs match via 1-to-1 bijection while pinned IDs and pointers stay strict."""
    expected = _base_doc()
    # Add a grandchild, compaction ref, subagent ref, and extension referencing t1#retry-1.
    expected[5]["trajectory"]["child_trajectory_ids"] = ["t1#retry-1#rewind-1"]
    expected.extend(
        [
            {
                "type": "trajectory",
                "session_id": "s1",
                "trajectory_id": "t1#retry-1#rewind-1",
                "trajectory": {
                    "parent_trajectory_id": "t1#retry-1",
                    "parent_reason": "rewind",
                    "parent_step_id": 2,
                    "parent_steps_excluded": True,
                    "ancestor_trajectory_ids": ["t1", "t1#retry-1"],
                    "trajectory_depth": 2,
                    "status": "completed",
                    "step_count": 1,
                    "first_step_id": 3,
                    "agent": {"name": "demo"},
                },
            },
            {
                "type": "step",
                "session_id": "s1",
                "trajectory_id": "t1#retry-1#rewind-1",
                "step": {
                    "step_id": 3,
                    "original_trajectory_id": "t1#retry-1",
                    "source": "agent",
                    "content": [{"type": "text", "text": "grandchild"}],
                    "compaction": {
                        "trigger": "subagent_handoff",
                        "compaction_trajectory_id": "t1#retry-1",
                    },
                    "actions": [
                        {
                            "action_id": "sub1",
                            "name": "delegate",
                            "canonical": {
                                "type": "subagent",
                                "subagent": {"trajectory_id": "t1#retry-1"},
                            },
                        }
                    ],
                    "stop_reason": "completed",
                },
            },
            {
                "type": "extension",
                "session_id": "s1",
                "trajectory_id": "t1#retry-1",
                "extension": {"namespace": "com.example.branch", "data": {"ok": True}},
            },
        ]
    )
    expected[0]["meta"]["manifest"]["trajectories"].append(
        {
            "type": "trajectory",
            "session_id": "s1",
            "trajectory_id": "t1#retry-1#rewind-1",
            "trajectory": {
                "parent_trajectory_id": "t1#retry-1",
                "parent_reason": "rewind",
                "parent_step_id": 2,
                "parent_steps_excluded": True,
                "agent": {"name": "demo"},
                "status": "completed",
                "step_count": 1,
                "first_step_id": 3,
            },
        }
    )

    pinned = {"t1"}

    # 1. Consistent rename of generated branch + grandchild everywhere PASSES.
    renamed = _replace_str_tree(copy.deepcopy(expected), "t1#retry-1", "t1#branch-xyz")
    renamed = _replace_str_tree(renamed, "t1#retry-1#rewind-1", "t1#branch-grandchild")
    assert_trajectories_semantically_equal(renamed, expected, pinned_trajectory_ids=pinned)

    # 2. Inconsistent pointer rename (child_trajectory_ids still holds old ID string!) FAILS.
    inconsistent = copy.deepcopy(renamed)
    inconsistent[2]["trajectory"]["child_trajectory_ids"] = ["t1#retry-1"]
    errs = compare_trajectories_documents(inconsistent, expected, pinned_trajectory_ids=pinned)
    assert errs

    # 3. Inconsistent compaction_trajectory_id pointer FAILS.
    bad_compaction = copy.deepcopy(renamed)
    bad_compaction[10]["step"]["compaction"]["compaction_trajectory_id"] = "t1#retry-1"
    errs = compare_trajectories_documents(bad_compaction, expected, pinned_trajectory_ids=pinned)
    assert errs

    # 4. Renaming an explicit pinned input trajectory_id ("t1" -> "t1-alt") FAILS.
    renamed_pinned = _replace_str_tree(copy.deepcopy(expected), "t1", "t1-alt")
    errs = compare_trajectories_documents(renamed_pinned, expected, pinned_trajectory_ids=pinned)
    assert errs and any("pinned trajectory_ids mismatch" in e for e in errs)


def test_alpha_equivalence_two_sibling_branches_swap_and_mismatch() -> None:
    """Two generated branches with distinct steps match only under a consistent 1-to-1 bijection."""
    expected: list[dict[str, Any]] = [
        {
            "type": "meta",
            "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
        },
        {
            "type": "trajectory",
            "trajectory_id": "t1",
            "trajectory": {
                "ancestor_trajectory_ids": [],
                "child_trajectory_ids": ["t1#retry-1", "t1#retry-2"],
                "trajectory_depth": 0,
                "status": "completed",
                "step_count": 1,
                "first_step_id": 1,
                "agent": {"name": "demo"},
            },
        },
        {
            "type": "step",
            "trajectory_id": "t1",
            "step": {
                "step_id": 1,
                "source": "user",
                "content": [{"type": "text", "text": "go"}],
            },
        },
        {
            "type": "trajectory",
            "trajectory_id": "t1#retry-1",
            "trajectory": {
                "parent_trajectory_id": "t1",
                "parent_reason": "retry",
                "parent_step_id": 1,
                "parent_steps_excluded": True,
                "ancestor_trajectory_ids": ["t1"],
                "trajectory_depth": 1,
                "status": "cancelled",
                "step_count": 1,
                "first_step_id": 2,
                "agent": {"name": "demo"},
            },
        },
        {
            "type": "step",
            "trajectory_id": "t1#retry-1",
            "step": {
                "step_id": 2,
                "source": "agent",
                "content": [{"type": "text", "text": "attempt A"}],
                "stop_reason": "cancelled",
            },
        },
        {
            "type": "trajectory",
            "trajectory_id": "t1#retry-2",
            "trajectory": {
                "parent_trajectory_id": "t1",
                "parent_reason": "retry",
                "parent_step_id": 1,
                "parent_steps_excluded": True,
                "ancestor_trajectory_ids": ["t1"],
                "trajectory_depth": 1,
                "status": "cancelled",
                "step_count": 1,
                "first_step_id": 2,
                "agent": {"name": "demo"},
            },
        },
        {
            "type": "step",
            "trajectory_id": "t1#retry-2",
            "step": {
                "step_id": 2,
                "source": "agent",
                "content": [{"type": "text", "text": "attempt B"}],
                "stop_reason": "cancelled",
            },
        },
    ]

    # Consistent swap of the two generated IDs (retry-1 <-> retry-2) PASSES.
    swapped = copy.deepcopy(expected)
    swapped[1]["trajectory"]["child_trajectory_ids"] = ["t1#retry-2", "t1#retry-1"]
    swapped[3]["trajectory_id"] = "t1#retry-2"
    swapped[4]["trajectory_id"] = "t1#retry-2"
    swapped[5]["trajectory_id"] = "t1#retry-1"
    swapped[6]["trajectory_id"] = "t1#retry-1"
    assert_trajectories_semantically_equal(swapped, expected, pinned_trajectory_ids={"t1"})

    # Swapping step contents WITHOUT updating child_trajectory_ids FAILS.
    mismatched_swap = copy.deepcopy(expected)
    mismatched_swap[4]["step"]["content"][0]["text"] = "attempt B"
    mismatched_swap[6]["step"]["content"][0]["text"] = "attempt A"
    errs = compare_trajectories_documents(mismatched_swap, expected, pinned_trajectory_ids={"t1"})
    assert errs


def test_consolidation_optional_session_record_and_pinned_id_extraction() -> None:
    """SessionRecord omission passes iff input events had no explicit {session} patch event."""
    expected = _base_doc()
    no_session = [r for r in copy.deepcopy(expected) if r["type"] != "session"]
    no_session[0]["meta"]["manifest"].pop("sessions", None)

    events_without_session_patch = [
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
        {
            "type": "event",
            "session_id": "s1",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2026-10-30T18:00:01Z",
                "step": {"source": "user", "content": [{"text": "hello"}]},
            },
        },
    ]
    events_with_session_patch = [
        *events_without_session_patch,
        {
            "type": "event",
            "session_id": "s1",
            "event": {
                "event_id": "e0",
                "timestamp": "2026-10-30T18:00:00Z",
                "session": {"title": "explicit"},
            },
        },
    ]

    assert pinned_trajectory_ids_for_events_input(events_without_session_patch) == {"t1"}
    opt_without = optional_session_ids_for_events_input(events_without_session_patch, expected)
    opt_with = optional_session_ids_for_events_input(events_with_session_patch, expected)
    assert opt_without == {"s1"}
    assert opt_with == set()

    assert_trajectories_semantically_equal(
        no_session, expected, optional_session_ids=opt_without, pinned_trajectory_ids={"t1"}
    )
    errs = compare_trajectories_documents(
        no_session, expected, optional_session_ids=opt_with, pinned_trajectory_ids={"t1"}
    )
    assert errs and any("missing required SessionRecord" in e for e in errs)


def test_extensible_v1_compat_allows_converter_private_keys_only() -> None:
    """``allow_extensible_v1_compat`` ignores private ``com.harborframework.v1`` keys only."""
    expected = _base_doc()
    expected[2]["trajectory"]["extensions"] = {
        "com.harborframework.v1": {
            "schema_version": "ATIF-v1.6",
            "omitted_final_metrics": True,
        },
        "com.example.other": {"k": 1},
    }
    expected[3]["step"]["extensions"] = {
        "com.harborframework.v1": {"original_timestamp": "2026-10-30"}
    }

    # Different private keys on Trajectory and omitted private-only extensions on Step PASS.
    actual = copy.deepcopy(expected)
    actual[2]["trajectory"]["extensions"]["com.harborframework.v1"] = {
        "schema_version": "ATIF-v1.6",
        "go_sdk_private_marker": 42,
    }
    actual[3]["step"].pop("extensions")
    assert_trajectories_semantically_equal(actual, expected, allow_extensible_v1_compat=True)

    # Without allow_extensible_v1_compat, private key differences FAIL.
    assert compare_trajectories_documents(actual, expected, allow_extensible_v1_compat=False)

    # Spec-defined key mismatch (`schema_version`) MUST still fail even with flag enabled.
    bad_spec_key = copy.deepcopy(actual)
    bad_spec_key[2]["trajectory"]["extensions"]["com.harborframework.v1"]["schema_version"] = (
        "ATIF-v1.8"
    )
    errs = compare_trajectories_documents(bad_spec_key, expected, allow_extensible_v1_compat=True)
    assert errs and any("schema_version" in e for e in errs)

    # Non-v1 namespace mismatch (`com.example.other`) MUST still fail.
    bad_other_ns = copy.deepcopy(actual)
    bad_other_ns[2]["trajectory"]["extensions"]["com.example.other"]["k"] = 999
    errs = compare_trajectories_documents(bad_other_ns, expected, allow_extensible_v1_compat=True)
    assert errs and any("com.example.other" in e for e in errs)

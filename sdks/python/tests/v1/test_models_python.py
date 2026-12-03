"""Python-specific unit tests for ``atif.v1`` Pydantic models.

Derived from ``harbor-framework/harbor@fc76b3a`` model unit tests
(``tests/unit/models/test_{content,content_audio,observation_result,step,tool_call,trajectory}.py``).
Language-agnostic ATIF v1.x document-validity vectors live in
``conformance/v1/`` and are exercised via ``test_conformance_v1_legacy.py``.
This module retains assertions specific to the Python SDK model layer:
constructor defaults, ``has_multimodal_content()``, audio MIME alias
normalization, ``to_json_dict()`` serialization and round-trips, and
Python-level constructor type checks / diagnostic messages.
"""

from typing import Literal

import pytest
from pydantic import ValidationError

from atif.v1 import (
    Agent,
    AudioSource,
    ContentPart,
    ImageSource,
    Observation,
    ObservationResult,
    Step,
    SubagentTrajectoryRef,
    ToolCall,
    Trajectory,
)


def _agent() -> Agent:
    return Agent(name="test-agent", version="1.0.0")


def _user_step(step_id: int = 1, message: str | list[ContentPart] = "hi") -> Step:
    return Step(step_id=step_id, source="user", message=message)


class TestPythonModelDefaults:
    """Verify default field values on ``atif.v1`` Pydantic models."""

    def test_trajectory_defaults(self) -> None:
        trajectory = Trajectory(agent=_agent(), steps=[_user_step()])

        assert trajectory.schema_version == "ATIF-v1.8"
        assert trajectory.session_id is None
        assert trajectory.trajectory_id is None
        assert trajectory.notes is None
        assert trajectory.final_metrics is None
        assert trajectory.continued_trajectory_ref is None
        assert trajectory.extra is None
        assert trajectory.subagent_trajectories is None

    def test_step_defaults(self) -> None:
        step = _user_step()

        assert step.timestamp is None
        assert step.model_name is None
        assert step.reasoning_effort is None
        assert step.reasoning_content is None
        assert step.tool_calls is None
        assert step.observation is None
        assert step.metrics is None
        assert step.is_copied_context is None
        assert step.llm_call_count is None
        assert step.extra is None

    def test_content_part_and_media_source_defaults(self) -> None:
        text_part = ContentPart(type="text", text="Hello")
        assert text_part.source is None

        image_part = ContentPart(
            type="image",
            source=ImageSource(media_type="image/png", path="images/test.png"),
        )
        assert image_part.text is None
        assert isinstance(image_part.source, ImageSource)

        audio_source = AudioSource(media_type="audio/wav", path="audio/clip.wav")
        assert audio_source.duration_sec is None
        audio_part = ContentPart(type="audio", source=audio_source)
        assert audio_part.text is None
        assert isinstance(audio_part.source, AudioSource)

    def test_tool_call_and_observation_result_defaults(self) -> None:
        tool_call = ToolCall(tool_call_id="c1", function_name="f", arguments={})
        assert tool_call.extra is None

        obs_result = ObservationResult()
        assert obs_result.source_call_id is None
        assert obs_result.content is None
        assert obs_result.subagent_trajectory_ref is None
        assert obs_result.extra is None

    def test_subagent_trajectory_ref_defaults(self) -> None:
        embedded_ref = SubagentTrajectoryRef(trajectory_id="sub-embedded")
        assert embedded_ref.trajectory_path is None
        assert embedded_ref.session_id is None
        assert embedded_ref.extra is None

        file_ref = SubagentTrajectoryRef(
            session_id="parent-run-042",
            trajectory_path="s3://trajectories/sub.json",
        )
        assert file_ref.trajectory_id is None


class TestAudioMediaTypeAliasNormalization:
    """Verify ``AudioSource`` normalizes non-registered MIME aliases on ingest."""

    @pytest.mark.parametrize(
        ("written", "canonical"),
        [
            ("audio/mp3", "audio/mpeg"),
            ("audio/mpga", "audio/mpeg"),
            ("audio/x-mpeg", "audio/mpeg"),
            ("audio/x-wav", "audio/wav"),
            ("audio/wave", "audio/wav"),
            ("audio/vnd.wave", "audio/wav"),
            ("audio/x-m4a", "audio/mp4"),
            ("audio/m4a", "audio/mp4"),
            ("audio/x-aac", "audio/aac"),
            ("audio/x-flac", "audio/flac"),
            ("audio/x-aiff", "audio/aiff"),
            ("AUDIO/WAV", "audio/wav"),
            ("  audio/mp3  ", "audio/mpeg"),
        ],
    )
    def test_aliases_normalize_to_canonical_media_type(self, written: str, canonical: str) -> None:
        source = AudioSource.model_validate({"media_type": written, "path": "audio/a"})
        assert source.media_type == canonical


class TestHasMultimodalContent:
    """Verify ``Trajectory.has_multimodal_content()`` across versions and scopes."""

    @pytest.mark.parametrize("version", ["ATIF-v1.6", "ATIF-v1.8"])
    def test_text_only_string_message_returns_false(
        self, version: Literal["ATIF-v1.6", "ATIF-v1.8"]
    ) -> None:
        trajectory = Trajectory(
            schema_version=version,
            session_id="test-session",
            agent=_agent(),
            steps=[
                _user_step(1, "Hello"),
                Step(step_id=2, source="agent", message="Hi there"),
            ],
        )
        assert trajectory.has_multimodal_content() is False

    def test_text_only_content_parts_returns_false(self) -> None:
        trajectory = Trajectory(
            schema_version="ATIF-v1.6",
            session_id="test-session",
            agent=_agent(),
            steps=[_user_step(1, [ContentPart(type="text", text="Only text")])],
        )
        assert trajectory.has_multimodal_content() is False

    def test_image_in_message_returns_true(self) -> None:
        trajectory = Trajectory(
            schema_version="ATIF-v1.6",
            session_id="test-session",
            agent=_agent(),
            steps=[
                _user_step(
                    1,
                    [
                        ContentPart(type="text", text="What is this?"),
                        ContentPart(
                            type="image",
                            source=ImageSource(media_type="image/png", path="images/test.png"),
                        ),
                    ],
                )
            ],
        )
        assert trajectory.has_multimodal_content() is True

    def test_image_in_observation_returns_true(self) -> None:
        trajectory = Trajectory(
            schema_version="ATIF-v1.6",
            session_id="test-session",
            agent=_agent(),
            steps=[
                Step(
                    step_id=1,
                    source="agent",
                    message="Here is the screenshot",
                    observation=Observation(
                        results=[
                            ObservationResult(
                                content=[
                                    ContentPart(
                                        type="image",
                                        source=ImageSource(
                                            media_type="image/png",
                                            path="images/screenshot.png",
                                        ),
                                    )
                                ]
                            )
                        ]
                    ),
                )
            ],
        )
        assert trajectory.has_multimodal_content() is True

    def test_audio_in_message_returns_true(self) -> None:
        trajectory = Trajectory(
            schema_version="ATIF-v1.8",
            agent=_agent(),
            steps=[
                _user_step(
                    1,
                    [
                        ContentPart(
                            type="audio",
                            source=AudioSource(media_type="audio/wav", path="a.wav"),
                        )
                    ],
                )
            ],
        )
        assert trajectory.has_multimodal_content() is True

    def test_audio_alias_in_observation_normalizes_and_returns_true(self) -> None:
        trajectory = Trajectory.model_validate(
            {
                "schema_version": "ATIF-v1.8",
                "agent": {"name": "a", "version": "1.0.0"},
                "steps": [
                    {
                        "step_id": 1,
                        "source": "agent",
                        "message": "Speaking.",
                        "observation": {
                            "results": [
                                {
                                    "content": [
                                        {
                                            "type": "audio",
                                            "source": {
                                                "media_type": "audio/mp3",
                                                "path": "audio/reply.mp3",
                                            },
                                        }
                                    ]
                                }
                            ]
                        },
                    }
                ],
            }
        )

        assert trajectory.has_multimodal_content() is True
        assert trajectory.steps[0].observation is not None
        content = trajectory.steps[0].observation.results[0].content
        assert isinstance(content, list)
        assert isinstance(content[0].source, AudioSource)
        assert content[0].source.media_type == "audio/mpeg"

    def test_does_not_recurse_into_subagent_trajectories(self) -> None:
        subagent = Trajectory(
            schema_version="ATIF-v1.8",
            trajectory_id="sub-media",
            agent=_agent(),
            steps=[
                _user_step(
                    1,
                    [
                        ContentPart(
                            type="audio",
                            source=AudioSource(media_type="audio/wav", path="sub.wav"),
                        )
                    ],
                )
            ],
        )
        parent = Trajectory(
            schema_version="ATIF-v1.8",
            agent=_agent(),
            steps=[_user_step(1, "Plain text parent")],
            subagent_trajectories=[subagent],
        )

        assert subagent.has_multimodal_content() is True
        assert parent.has_multimodal_content() is False


class TestTrajectoryJsonSerialization:
    """Verify ``to_json_dict()`` and ``exclude_none`` serialization round-trips."""

    def test_multimodal_image_to_json_dict_and_exclude_none(self) -> None:
        trajectory = Trajectory(
            schema_version="ATIF-v1.6",
            session_id="test-session",
            agent=_agent(),
            steps=[
                _user_step(
                    1,
                    [
                        ContentPart(type="text", text="Describe this image"),
                        ContentPart(
                            type="image",
                            source=ImageSource(media_type="image/png", path="images/flower.png"),
                        ),
                    ],
                ),
                Step(step_id=2, source="agent", message="It is a flower"),
            ],
        )

        compact = trajectory.to_json_dict()
        assert compact["schema_version"] == "ATIF-v1.6"
        assert "notes" not in compact
        assert "source" not in compact["steps"][0]["message"][0]
        assert compact["steps"][0]["message"][1]["source"]["path"] == "images/flower.png"

        with_nulls = trajectory.to_json_dict(exclude_none=False)
        assert with_nulls["notes"] is None
        assert with_nulls["steps"][0]["message"][0]["source"] is None

    def test_audio_round_trips_through_to_json_dict(self) -> None:
        trajectory = Trajectory(
            schema_version="ATIF-v1.8",
            agent=_agent(),
            steps=[
                _user_step(
                    1,
                    [
                        ContentPart(
                            type="audio",
                            source=AudioSource(media_type="audio/flac", path="a.flac"),
                        )
                    ],
                )
            ],
        )

        reloaded = Trajectory.model_validate(trajectory.to_json_dict())
        message = reloaded.steps[0].message
        assert isinstance(message, list)
        assert isinstance(message[0].source, AudioSource)
        assert message[0].source.media_type == "audio/flac"

    def test_v1_7_optional_fields_round_trip(self) -> None:
        trajectory = Trajectory(
            session_id="rt",
            agent=_agent(),
            steps=[
                _user_step(1, "q"),
                Step(
                    step_id=2,
                    source="agent",
                    message="",
                    llm_call_count=0,
                    tool_calls=[
                        ToolCall(
                            tool_call_id="c1",
                            function_name="dispatch",
                            arguments={},
                            extra={"retries": 0},
                        )
                    ],
                    observation=Observation(
                        results=[
                            ObservationResult(
                                source_call_id="c1",
                                content="ok",
                                extra={"retrieval_score": 0.9},
                            )
                        ]
                    ),
                ),
            ],
            subagent_trajectories=[
                Trajectory(
                    session_id="sub-session",
                    trajectory_id="sub",
                    agent=Agent(name="sub-agent", version="1.0"),
                    steps=[_user_step()],
                )
            ],
        )

        rebuilt = Trajectory.model_validate(trajectory.to_json_dict())
        assert rebuilt.schema_version == trajectory.schema_version
        assert rebuilt.steps[1].llm_call_count == 0
        assert rebuilt.steps[1].tool_calls is not None
        assert rebuilt.steps[1].tool_calls[0].extra == {"retries": 0}
        assert rebuilt.steps[1].observation is not None
        assert rebuilt.steps[1].observation.results[0].extra == {"retrieval_score": 0.9}
        assert rebuilt.subagent_trajectories is not None
        assert rebuilt.subagent_trajectories[0].trajectory_id == "sub"


class TestPythonModelTypeAndCompatibilityChecks:
    """Verify Python-level constructor diagnostics and frozen Harbor behavior."""

    @pytest.mark.parametrize("version", ["ATIF-v1.6", "ATIF-v1.7"])
    def test_earlier_schema_versions_validate_without_session_id_in_pydantic(
        self, version: Literal["ATIF-v1.6", "ATIF-v1.7"]
    ) -> None:
        trajectory = Trajectory(schema_version=version, agent=_agent(), steps=[_user_step()])
        assert trajectory.schema_version == version
        assert trajectory.session_id is None

    def test_mismatched_source_instances_raise_descriptive_errors(self) -> None:
        with pytest.raises(ValidationError, match="requires a AudioSource"):
            ContentPart(
                type="audio",
                source=ImageSource(media_type="image/png", path="a.png"),
            )

        with pytest.raises(ValidationError, match="requires a ImageSource"):
            ContentPart(
                type="image",
                source=AudioSource(media_type="audio/wav", path="a.wav"),
            )

    def test_fractional_float_llm_call_count_rejected(self) -> None:
        with pytest.raises(ValidationError, match="llm_call_count"):
            Step.model_validate(
                {"step_id": 1, "source": "agent", "message": "x", "llm_call_count": 1.5}
            )

    def test_v1_6_subagent_ref_session_id_only_loads_while_v1_7_and_standalone_reject(
        self,
    ) -> None:
        def _payload(version: str, *, session_id: str = "worker") -> dict[str, object]:
            return {
                "schema_version": version,
                "session_id": "parent",
                "agent": {"name": "a", "version": "1.0.0"},
                "steps": [
                    {
                        "step_id": 1,
                        "source": "agent",
                        "message": "delegate",
                        "tool_calls": [
                            {
                                "tool_call_id": "call_1",
                                "function_name": "delegate",
                                "arguments": {},
                            }
                        ],
                        "observation": {
                            "results": [
                                {
                                    "source_call_id": "call_1",
                                    "subagent_trajectory_ref": [{"session_id": session_id}],
                                }
                            ]
                        },
                    }
                ],
            }

        # ATIF-v1.6 (and earlier) allows session_id-only subagent refs.
        v16 = Trajectory.model_validate(_payload("ATIF-v1.6"))
        assert v16.steps[0].observation is not None
        refs = v16.steps[0].observation.results[0].subagent_trajectory_ref
        assert refs is not None and refs[0].session_id == "worker"
        assert refs[0].trajectory_id is None and refs[0].trajectory_path is None

        # Round-trip through JSON dict preserves the legacy v1.6 ref.
        v16_rt = Trajectory.model_validate(v16.to_json_dict())
        assert v16_rt.to_json_dict() == v16.to_json_dict()

        # Explicit empty session_id is still rejected even in v1.6.
        with pytest.raises(ValidationError, match="SubagentTrajectoryRef must be resolvable"):
            Trajectory.model_validate(_payload("ATIF-v1.6", session_id=""))

        # ATIF-v1.7+ continues to require trajectory_id or trajectory_path.
        with pytest.raises(ValidationError, match="SubagentTrajectoryRef must be resolvable"):
            Trajectory.model_validate(_payload("ATIF-v1.7"))

        # Nested subagent_trajectories enforce their own schema_version
        # (they must not inherit a parent's ATIF-v1.6 leniency).
        nested = _payload("ATIF-v1.6")
        nested["subagent_trajectories"] = [
            {**_payload("ATIF-v1.7"), "trajectory_id": "child-v17"},
        ]
        with pytest.raises(ValidationError, match="SubagentTrajectoryRef must be resolvable"):
            Trajectory.model_validate(nested)

        # Standalone SubagentTrajectoryRef without <= v1.6 context remains strict.
        with pytest.raises(ValidationError, match="SubagentTrajectoryRef must be resolvable"):
            SubagentTrajectoryRef(session_id="worker")

        # Explicit pre-v1.7 validation context also works standalone.
        ctx_ref = SubagentTrajectoryRef.model_validate(
            {"session_id": "worker"},
            context={"atif_v1_schema_version": "ATIF-v1.6"},
        )
        assert ctx_ref.session_id == "worker"

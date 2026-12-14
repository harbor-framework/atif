"""Pydantic models for Agent Trajectory Interchange Format (ATIF).

This module provides Pydantic models for validating and constructing
trajectory data following the ATIF specification (RFC 0001).
"""

from typing import Literal

from atif._optional import require_pydantic

require_pydantic("atif.v1")

from atif.v1.agent import Agent  # noqa: E402
from atif.v1.content import (  # noqa: E402
    AudioMediaType,
    AudioSource,
    ContentPart,
    ImageSource,
)
from atif.v1.final_metrics import FinalMetrics  # noqa: E402
from atif.v1.metrics import Metrics  # noqa: E402
from atif.v1.observation import Observation  # noqa: E402
from atif.v1.observation_result import ObservationResult  # noqa: E402
from atif.v1.step import Step  # noqa: E402
from atif.v1.subagent_trajectory_ref import SubagentTrajectoryRef  # noqa: E402
from atif.v1.tool_call import ToolCall  # noqa: E402
from atif.v1.trajectory import Trajectory  # noqa: E402
from atif.v1.utils import ModelUsage  # noqa: E402

# Compatibility type aliases matching PyPI `atif==1.8.0` exports.
ContentPartType = Literal["text", "image", "audio"]
ImageMediaType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]
ReasoningEffort = str | float
StepSource = Literal["system", "user", "agent"]

__all__ = [
    "Agent",
    "AudioMediaType",
    "AudioSource",
    "ContentPart",
    "ContentPartType",
    "FinalMetrics",
    "ImageMediaType",
    "ImageSource",
    "Metrics",
    "ModelUsage",
    "Observation",
    "ObservationResult",
    "ReasoningEffort",
    "Step",
    "StepSource",
    "SubagentTrajectoryRef",
    "ToolCall",
    "Trajectory",
]

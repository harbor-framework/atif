"""Pydantic models for Agent Trajectory Interchange Format (ATIF).

This module provides Pydantic models for validating and constructing
trajectory data following the ATIF specification (RFC 0001).
"""

from typing import Literal

from atif.v1.agent import Agent
from atif.v1.content import (
    AudioMediaType,
    AudioSource,
    ContentPart,
    ImageSource,
)
from atif.v1.final_metrics import FinalMetrics
from atif.v1.metrics import Metrics
from atif.v1.observation import Observation
from atif.v1.observation_result import ObservationResult
from atif.v1.step import Step
from atif.v1.subagent_trajectory_ref import SubagentTrajectoryRef
from atif.v1.tool_call import ToolCall
from atif.v1.trajectory import Trajectory
from atif.v1.utils import ModelUsage

# Compatibility type aliases matching the PyPI `atif==1.8.0` v1-only exports.
ImageMediaType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]
ReasoningEffort = str | float

__all__ = [
    "Agent",
    "AudioMediaType",
    "AudioSource",
    "ContentPart",
    "FinalMetrics",
    "ImageMediaType",
    "ImageSource",
    "Metrics",
    "ModelUsage",
    "Observation",
    "ObservationResult",
    "ReasoningEffort",
    "Step",
    "SubagentTrajectoryRef",
    "ToolCall",
    "Trajectory",
]

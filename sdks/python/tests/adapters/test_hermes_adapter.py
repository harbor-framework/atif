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

"""Tests for the Hermes session adapter."""

from __future__ import annotations

from typing import Any

from atif.adapters._common.events import consolidate_events
from atif.adapters.hermes.translator import translate_hermes_to_atif_events


def _session() -> dict[str, Any]:
    """Return a made-up exported session: one user message and one reply."""
    return {
        "id": "demo-session",
        "started_at": 1798000000.0,
        "messages": [
            {"id": 1, "role": "user", "content": "look at a.txt", "timestamp": 1798000001.0},
            {"id": 2, "role": "assistant", "content": "I read it.", "timestamp": 1798000002.0},
        ],
    }


def test_user_and_assistant_text_become_one_step_each() -> None:
    trajectory = consolidate_events(translate_hermes_to_atif_events(_session()), bundle=False)

    steps = [(step.source, [part.text for part in step.content or []]) for step in trajectory.steps]
    assert steps == [("user", ["look at a.txt"]), ("agent", ["I read it."])]

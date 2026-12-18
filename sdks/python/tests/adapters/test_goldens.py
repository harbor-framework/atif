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

"""Golden fixture parity and strict ATIF v2.0 validation for all built-in adapters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import atif
from atif import adapters
from atif.findings import Severity

FIXTURES = Path(__file__).parent / "fixtures"
_EXPLICIT_AGENT_STEMS = frozenset({"legacy_chat"})


def _discover_golden_pairs() -> list[tuple[str, Path, Path]]:
    pairs: list[tuple[str, Path, Path]] = []
    for golden in sorted(FIXTURES.glob("*/*.expected.atif.jsonl")):
        agent = golden.parent.name.replace("_", "-")
        stem = golden.name.removesuffix(".expected.atif.jsonl")
        inp = golden.with_name(f"{stem}.jsonl")
        if inp.is_file():
            pairs.append((agent, inp, golden))
    return pairs


def _parse_jsonl(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.mark.parametrize(
    ("agent", "input_path", "golden_path"),
    _discover_golden_pairs(),
    ids=lambda v: str(v.relative_to(FIXTURES)) if isinstance(v, Path) else str(v),
)
def test_adapter_golden_fixture(
    tmp_path: Path, agent: str, input_path: Path, golden_path: Path
) -> None:
    """Fixture validates strictly as ATIF-E and ATIF and matches its checked-in golden."""
    explicit = input_path.stem in _EXPLICIT_AGENT_STEMS
    if not explicit:
        assert adapters.detect_adapter(input_path) == agent

    events = list(adapters.iter_events(input_path, from_format=agent if explicit else None))
    ev_path = tmp_path / f"{input_path.stem}.atif-e.jsonl"
    with atif.EventWriter(
        ev_path,
        auto_seq=False,
        extensions=adapters.adapter_meta_extensions(agent),
    ) as writer:
        for rec in events:
            writer.write(rec)
    ev_errors = [f for f in atif.validate(ev_path) if f.severity == Severity.ERROR]
    assert ev_errors == [], ev_errors

    doc = adapters.load(input_path, from_format=agent if explicit else None)
    assert doc.meta.extensions == adapters.adapter_meta_extensions(agent)

    out_path = tmp_path / f"{input_path.stem}.atif.jsonl"
    atif.dump(doc, out_path)
    traj_errors = [f for f in atif.validate(out_path) if f.severity == Severity.ERROR]
    assert traj_errors == [], traj_errors

    actual = _parse_jsonl(out_path.read_text(encoding="utf-8"))
    expected = _parse_jsonl(golden_path.read_text(encoding="utf-8"))
    # Keep goldens resilient to SDK version bumps while asserting exact provenance above.
    exp_ext = (
        expected[0].get("meta", {}).get("extensions", {}).get(adapters.ADAPTER_EXTENSION_NAMESPACE)
    )
    if isinstance(exp_ext, dict) and "version" in exp_ext:
        exp_ext["version"] = atif.__version__
    assert actual == expected

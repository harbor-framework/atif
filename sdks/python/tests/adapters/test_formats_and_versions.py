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

"""Tests for zero-dependency ``{format}@{version}`` parsing and PEP 440 version matching."""

from __future__ import annotations

import pytest

from atif.adapters.formats import (
    ATIF_V1_FORMAT,
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    FormatSpec,
    canonicalize_version_specifier,
    parse_format_spec,
    parse_version,
    specifier_specificity,
    specifier_version_rank,
    validate_version_specifier,
    version_matches,
    version_sort_key,
)
from atif.errors import UnsupportedFormatError


def test_parse_format_spec_normalization_and_atif_aliases() -> None:
    assert parse_format_spec("claude-code") == FormatSpec("claude-code", None)
    assert parse_format_spec("  Claude_Code@2.1.34 ") == FormatSpec("claude-code", "2.1.34")
    assert str(parse_format_spec("codex@0.178.0")) == "codex@0.178.0"

    assert str(parse_format_spec("atif")) == ATIF_V2_FORMAT
    assert str(parse_format_spec("atif@2")) == ATIF_V2_FORMAT
    assert str(parse_format_spec("ATIF@2.0")) == ATIF_V2_FORMAT
    assert parse_format_spec("atif@2.0").is_atif_v2_trajectories

    assert str(parse_format_spec("atif-e")) == ATIF_V2_EVENTS_FORMAT
    assert str(parse_format_spec("atif_e@2.0")) == ATIF_V2_EVENTS_FORMAT
    assert parse_format_spec("atif-e@2.0").is_atif_v2_events

    assert str(parse_format_spec("atif@1")) == ATIF_V1_FORMAT
    assert parse_format_spec("atif@1.0").is_atif_v1
    assert parse_format_spec("atif@1.8").is_atif_v1

    with pytest.raises(UnsupportedFormatError, match="Unsupported ATIF format"):
        parse_format_spec("atif@3.0")
    with pytest.raises(UnsupportedFormatError, match="atif-e@2.0"):
        parse_format_spec("atif-e@1.8")

    for bad in ("", "   ", "@2.0", "codex@", "a@b@c", "bad name", "codex@1 2"):
        with pytest.raises(ValueError):
            parse_format_spec(bad)


def test_pep440_version_ordering_and_specifiers() -> None:
    ordered = [
        "0.1.0.dev1",
        "0.1.0a1",
        "0.1.0a2",
        "0.1.0b1",
        "0.1.0rc1",
        "0.1.0",
        "0.1.0.post1",
        "0.1.1",
        "0.177.1",
        "0.180.0",
        "1.0",
        "1!0.1",
    ]
    parsed = [parse_version(v) for v in ordered]
    assert all(p is not None for p in parsed)
    keys = [p.sort_key() for p in parsed if p is not None]
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)

    # Trailing zeros normalize identically (1.0 == 1.0.0).
    assert version_matches("1.0", "==1.0.0")
    assert version_matches("1.0.0", "1.0")

    # Compound ranges (exact example from adapter spec).
    spec = ">=0.177.1, <0.180.0"
    assert not version_matches("0.177.0", spec)
    assert version_matches("0.177.1", spec)
    assert version_matches("0.179.9", spec)
    assert not version_matches("0.180.0", spec)

    # Wildcards, compatible release ~=, !=, exact labels, and None / '*'.
    assert version_matches("1.2.5", "==1.2.*")
    assert not version_matches("1.3.0", "==1.2.*")
    assert version_matches("1.3.0", "!=1.2.*")
    assert version_matches("1.4.9", "~=1.4.2")
    assert not version_matches("1.4.1", "~=1.4.2")
    assert not version_matches("1.5.0", "~=1.4.2")
    assert version_matches("2.1.34", "2.1.34")
    assert version_matches("2026-01-preview", "2026-01-preview")
    assert version_matches("2026-01-preview", "===2026-01-preview")
    assert not version_matches("2026-01-preview", ">=1.0")
    assert version_matches("any", None)
    assert version_matches("any", "*")
    assert version_matches(None, ">=1.0,<2.0")

    # Specificity ranking: exact (3) > bounded/wildcard/~= (2) > half-bounded (1) > any (0).
    assert specifier_specificity("2.1.34") == 3
    assert specifier_specificity("==2.1.34") == 3
    assert specifier_specificity(">=1.0,==1.2.3") == 3
    assert specifier_specificity(">=0.177.1, <0.180.0") == 2
    assert specifier_specificity("==1.2.*") == 2
    assert specifier_specificity(">=1.0,==1.2.*") == 2
    assert specifier_specificity("!=1.0,==1.2.*") == 2
    assert specifier_specificity("~=1.4.2") == 2
    assert specifier_specificity(">=2.0") == 1
    assert specifier_specificity(None) == 0
    assert specifier_specificity("*") == 0

    # Canonical specifier normalization collapses whitespace and clause order.
    assert canonicalize_version_specifier(None) is None
    assert canonicalize_version_specifier("*") is None
    assert canonicalize_version_specifier(">=1.0, <2.0") == canonicalize_version_specifier(
        "<2.0,>=1.0"
    )

    # Highest version sorting favors PEP 440 semantic order.
    assert max(["1.9.0", "1.10.0", "2.0.0rc1", "2.0.0"], key=version_sort_key) == "2.0.0"

    # specifier_version_rank orders open-ended > higher upper > lower upper cleanly.
    ranked_specs = [
        None,
        "2026-01-alpha",
        "==1.0.0",
        "==1.2.9",
        "==1.2.*",
        "~=1.4.0",
        ">=1.0,<2.0,<=1.5",
        ">=1.0,<2.0",
        ">=1.5,<2.0",
        ">=1.0",
        ">=2.0",
    ]
    ranks = [specifier_version_rank(s) for s in ranked_specs]
    assert ranks == sorted(ranks)
    assert len(set(ranks)) == len(ranks)


def test_invalid_version_specifiers_rejected() -> None:
    for bad in (">=not-a-ver", ">=1.2.*", "~=1", "===a b"):
        with pytest.raises(ValueError):
            validate_version_specifier(bad)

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

"""Zero-dependency ``{format}@{version}`` parser and PEP 440 version specifier matcher."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from atif.errors import UnsupportedFormatError

ATIF_V2_FORMAT = "atif@2.0"
ATIF_V2_EVENTS_FORMAT = "atif-e@2.0"
ATIF_V1_FORMAT = "atif@1.8"

_ATIF_V1_VERSIONS: frozenset[str] = frozenset({f"1.{n}" for n in range(9)} | {"1"})
_ATIF_V2_VERSIONS: frozenset[str] = frozenset({"2", "2.0"})

# PEP 440 version regex (without external `packaging` dependency).
_PEP440_VERSION_RE = re.compile(
    r"^\s*v?"
    r"(?:(?P<epoch>[0-9]+)!)?"
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_\.]?(?P<pre_l>alpha|beta|preview|pre|rc|a|b|c)[-_\.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:-(?P<post_n1>[0-9]+)|[-_\.]?(?P<post_l>post|rev|r)[-_\.]?(?P<post_n2>[0-9]+)?)?"
    r"(?:[-_\.]?(?P<dev_l>dev)[-_\.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-zA-Z0-9]+(?:[-_\.][a-zA-Z0-9]+)*))?"
    r"\s*$",
    re.IGNORECASE,
)

_CLAUSE_RE = re.compile(r"^\s*(?P<op>===|==|!=|<=|>=|~=|<|>)?\s*(?P<ver>[^,\s]+)\s*$")
_PRE_MAP: dict[str, int] = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "c": 2,
    "rc": 2,
    "pre": 2,
    "preview": 2,
}


def normalize_format_name(name: str) -> str:
    """Normalize a format or harness name to lowercase hyphen-separated form."""
    return name.strip().lower().replace("_", "-")


@dataclass(frozen=True, slots=True)
class FormatSpec:
    """Parsed ``{format}`` or ``{format}@{version}`` format specifier."""

    format: str
    version: str | None = None

    def __str__(self) -> str:
        return f"{self.format}@{self.version}" if self.version is not None else self.format

    @property
    def is_atif(self) -> bool:
        """Return ``True`` when this specifier targets ATIF itself (``atif`` or ``atif-e``)."""
        return self.format in ("atif", "atif-e")

    @property
    def is_atif_v2_trajectories(self) -> bool:
        return self.format == "atif" and (self.version is None or self.version in _ATIF_V2_VERSIONS)

    @property
    def is_atif_v2_events(self) -> bool:
        return self.format == "atif-e" and (
            self.version is None or self.version in _ATIF_V2_VERSIONS
        )

    @property
    def is_atif_v1(self) -> bool:
        return self.format == "atif" and self.version in _ATIF_V1_VERSIONS


def parse_format_spec(raw: str, *, canonicalize_atif: bool = True) -> FormatSpec:
    """Parse ``{format}`` or ``{format}@{version}`` into a normalized :class:`FormatSpec`.

    Raises :class:`ValueError` on empty or malformed syntax, and
    :class:`~atif.errors.UnsupportedFormatError` for unsupported ATIF versions (e.g.
    ``atif@3.0`` or ``atif-e@1.8``).
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Format specifier must be a non-empty string.")
    text = raw.strip()
    if "@" in text:
        parts = text.split("@")
        if len(parts) != 2:
            raise ValueError(
                f"Invalid format specifier {raw!r}: expected '<format>' or '<format>@<version>'."
            )
        fmt = normalize_format_name(parts[0])
        ver = parts[1].strip()
        if not fmt or not ver:
            raise ValueError(
                f"Invalid format specifier {raw!r}: both format and version must be non-empty."
            )
        if any(ch.isspace() for ch in fmt) or any(ch.isspace() for ch in ver):
            raise ValueError(f"Invalid format specifier {raw!r}: whitespace is not allowed.")
        spec = FormatSpec(format=fmt, version=ver)
    else:
        fmt = normalize_format_name(text)
        if not fmt or any(ch.isspace() for ch in fmt):
            raise ValueError(f"Invalid format specifier {raw!r}.")
        spec = FormatSpec(format=fmt, version=None)

    if canonicalize_atif and spec.is_atif:
        return canonicalize_atif_spec(spec)
    return spec


def canonicalize_atif_spec(spec: FormatSpec) -> FormatSpec:
    """Normalize built-in ATIF format aliases and reject unsupported ATIF versions."""
    if spec.format == "atif":
        if spec.version is None or spec.version in _ATIF_V2_VERSIONS:
            return FormatSpec(format="atif", version="2.0")
        if spec.version == "1":
            return FormatSpec(format="atif", version="1.8")
        if spec.version in _ATIF_V1_VERSIONS:
            return spec
        raise UnsupportedFormatError(
            f"Unsupported ATIF format version {str(spec)!r}; "
            "supported versions are atif@2.0, atif-e@2.0, and atif@1.0..atif@1.8."
        )
    if spec.format == "atif-e":
        if spec.version is None or spec.version in _ATIF_V2_VERSIONS:
            return FormatSpec(format="atif-e", version="2.0")
        raise UnsupportedFormatError(
            f"Unsupported ATIF events format version {str(spec)!r}; only atif-e@2.0 is supported."
        )
    return spec


@dataclass(frozen=True, slots=True)
class ParsedVersion:
    """PEP 440 parsed version with total ordering semantics.

    Note: :meth:`sort_key` ignores ``+local`` build metadata and ordering comparisons include
    pre-releases directly (intentionally permissive for coding-agent version labels).
    """

    epoch: int
    release: tuple[int, ...]
    pre: tuple[int, int] | None = None
    post: int | None = None
    dev: int | None = None
    local: str | None = None

    def _normalized_release(self) -> tuple[int, ...]:
        parts = list(self.release)
        while len(parts) > 1 and parts[-1] == 0:
            parts.pop()
        return tuple(parts)

    def sort_key(self) -> tuple[Any, ...]:
        """Return a PEP 440 comparison tuple (ignoring ``+local`` metadata)."""
        rel = self._normalized_release()
        if self.pre is None and self.post is None and self.dev is not None:
            # Final dev release sorts before any pre-release of the same release.
            pre_key: tuple[int, int, int] = (-1, 0, 0)
            post_key: tuple[int, int] = (0, 0)
            dev_key: tuple[int, int] = (0, self.dev)
        else:
            pre_key = (0, self.pre[0], self.pre[1]) if self.pre is not None else (1, 0, 0)
            post_key = (1, self.post) if self.post is not None else (0, 0)
            dev_key = (0, self.dev) if self.dev is not None else (1, 0)
        return (self.epoch, rel, pre_key, post_key, dev_key)


def parse_version(raw: str) -> ParsedVersion | None:
    """Parse a PEP 440 version string, or return ``None`` for non-PEP-440 exact labels."""
    m = _PEP440_VERSION_RE.match(raw)
    if m is None:
        return None
    epoch = int(m.group("epoch")) if m.group("epoch") else 0
    release = tuple(int(p) for p in m.group("release").split("."))
    pre: tuple[int, int] | None = None
    if m.group("pre_l"):
        pre = (_PRE_MAP[m.group("pre_l").lower()], int(m.group("pre_n") or 0))
    post: int | None = None
    if m.group("post_n1") is not None:
        post = int(m.group("post_n1"))
    elif m.group("post_l") is not None:
        post = int(m.group("post_n2") or 0)
    dev = int(m.group("dev_n") or 0) if m.group("dev_l") is not None else None
    local = m.group("local")
    return ParsedVersion(
        epoch=epoch,
        release=release,
        pre=pre,
        post=post,
        dev=dev,
        local=local.lower() if local else None,
    )


def _prefix_match(version: ParsedVersion, prefix: tuple[int, ...], epoch: int) -> bool:
    if version.epoch != epoch:
        return False
    padded = version.release + (0,) * max(0, len(prefix) - len(version.release))
    return padded[: len(prefix)] == prefix


def _parse_wildcard(ver_str: str) -> tuple[int, tuple[int, ...]]:
    base = ver_str[:-2]
    epoch = 0
    if "!" in base:
        ep_s, base = base.split("!", 1)
        epoch = int(ep_s)
    if base.lower().startswith("v"):
        base = base[1:]
    parts = tuple(int(p) for p in base.split("."))
    if not parts:
        raise ValueError(f"Invalid wildcard version specifier {ver_str!r}.")
    return epoch, parts


def _clause_matches(version_str: str, parsed: ParsedVersion | None, op: str, target: str) -> bool:
    if op == "===":
        return version_str.strip().lower() == target.strip().lower()

    if target.endswith(".*"):
        if op not in ("==", "!="):
            raise ValueError(f"Wildcard '.*' is only valid with '==' or '!=', got {op + target!r}.")
        if parsed is None:
            return op == "!="
        epoch, prefix = _parse_wildcard(target)
        matched = _prefix_match(parsed, prefix, epoch)
        return matched if op == "==" else not matched

    target_parsed = parse_version(target)
    if op in ("==", "!="):
        if parsed is not None and target_parsed is not None:
            eq = parsed.sort_key() == target_parsed.sort_key()
        else:
            eq = version_str.strip().lower() == target.strip().lower()
        return eq if op == "==" else not eq

    if target_parsed is None:
        raise ValueError(f"Ordering operator {op!r} requires a PEP 440 version, got {target!r}.")
    if parsed is None:
        return False

    if op == "~=":
        if len(target_parsed.release) < 2:
            raise ValueError(
                f"Compatible release '~=' requires at least two release segments, got {target!r}."
            )
        prefix = target_parsed.release[:-1]
        return parsed.sort_key() >= target_parsed.sort_key() and _prefix_match(
            parsed, prefix, target_parsed.epoch
        )

    lhs = parsed.sort_key()
    rhs = target_parsed.sort_key()
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    if op == ">=":
        return lhs >= rhs
    raise ValueError(f"Unsupported version operator {op!r}.")


def _parse_clauses(spec: str | None) -> list[tuple[str, str]]:
    if spec is None:
        return []
    text = spec.strip()
    if not text or text == "*":
        return []
    clauses: list[tuple[str, str]] = []
    for raw_clause in text.split(","):
        m = _CLAUSE_RE.match(raw_clause)
        if m is None:
            raise ValueError(f"Invalid version specifier clause {raw_clause!r} in {spec!r}.")
        op = m.group("op") or "=="
        ver = m.group("ver")
        if ver.endswith(".*"):
            if op not in ("==", "!="):
                raise ValueError(f"Invalid wildcard operator in {spec!r}.")
            _parse_wildcard(ver)
        elif op in ("<", "<=", ">", ">=", "~="):
            pv = parse_version(ver)
            if pv is None:
                raise ValueError(f"Invalid version {ver!r} for operator {op!r} in {spec!r}.")
            if op == "~=" and len(pv.release) < 2:
                raise ValueError(f"Compatible release '~=' requires >=2 segments in {spec!r}.")
        clauses.append((op, ver))
    return clauses


def validate_version_specifier(spec: str | None) -> None:
    """Validate a PEP 440 version specifier or exact label string."""
    _parse_clauses(spec)


def canonicalize_version_specifier(spec: str | None) -> str | None:
    """Return a whitespace- and order-normalized specifier string, or ``None`` for unbounded."""
    clauses = _parse_clauses(spec)
    if not clauses:
        return None
    normalized = sorted(f"{op}{ver.strip()}" for op, ver in clauses)
    return ",".join(normalized)


def version_matches(version: str | None, spec: str | None) -> bool:
    """Return ``True`` if ``version`` satisfies PEP 440 specifier ``spec`` (or exact label).

    - ``spec is None`` or ``spec == "*"`` matches any version (including ``None``).
    - ``version is None`` matches any specifier (caller did not pin a version).
    - A bare label without an operator (e.g. ``"2.1.34"``) is treated as ``"==2.1.34"``.
    - Ordering clauses include pre-releases and ignore ``+local`` segments.
    """
    clauses = _parse_clauses(spec)
    if not clauses or version is None:
        return True

    parsed = parse_version(version)
    return all(_clause_matches(version, parsed, op, target) for op, target in clauses)


def specifier_specificity(spec: str | None) -> int:
    """Rank specifier narrowness for tie-breaking: exact (3) > bounded (2) > half (1) > any (0)."""
    clauses = _parse_clauses(spec)
    if not clauses:
        return 0
    if any(op in ("==", "===") and not ver.endswith(".*") for op, ver in clauses):
        return 3
    ops = {op for op, _ in clauses}
    has_wildcard = any(op == "==" and ver.endswith(".*") for op, ver in clauses)
    has_compat = "~=" in ops
    has_lower = bool(ops & {">", ">="})
    has_upper = bool(ops & {"<", "<="})
    if has_wildcard or has_compat or (has_lower and has_upper):
        return 2
    return 1


def version_sort_key(version: str) -> tuple[int, Any]:
    """Return a deterministic sort key favoring higher PEP 440 versions over opaque labels."""
    parsed = parse_version(version)
    if parsed is not None:
        return (1, parsed.sort_key())
    return (0, version.lower())


def _bumped_prefix_key(epoch: int, prefix: tuple[int, ...]) -> tuple[int, Any]:
    bumped = (*prefix[:-1], prefix[-1] + 1)
    return (1, ParsedVersion(epoch=epoch, release=bumped).sort_key())


def specifier_version_rank(spec: str | None) -> tuple[int, tuple[int, Any], int, tuple[int, Any]]:
    """Return a comparable rank favoring higher version ranges when auto-picking unpinned formats.

    Unbounded (``None`` / ``"*"``) ranks below version-pinned ranges in this helper because
    callers explicitly handle unbounded defaults before falling back to highest-version selection.
    Among version-pinned specifiers, open-ended ranges (``>=X`` / ``>X`` / exclusion-only) outrank
    bounded/exact ranges; bounded/exact ranges compare by their effective upper bound (tightest
    ``min`` across upper clauses, with wildcard ``==1.2.*`` and compatible ``~=1.2.3`` treated as
    exclusive ``<1.3``), breaking equal upper-bound ties by highest lower bound.
    """
    min_key: tuple[int, Any] = (0, "")
    clauses = _parse_clauses(spec)
    if not clauses:
        return (0, min_key, 0, min_key)

    exact_bounds: list[tuple[tuple[int, Any], int]] = []
    upper_bounds: list[tuple[tuple[int, Any], int]] = []
    lower_bounds: list[tuple[tuple[int, Any], int]] = []
    for op, ver in clauses:
        if ver.endswith(".*"):
            epoch, prefix = _parse_wildcard(ver)
            if op == "==":
                lower_bounds.append(((1, ParsedVersion(epoch=epoch, release=prefix).sort_key()), 0))
                upper_bounds.append((_bumped_prefix_key(epoch, prefix), -1))
            continue

        key = version_sort_key(ver)
        if op in ("==", "==="):
            exact_bounds.append((key, 0))
            lower_bounds.append((key, 0))
        elif op == "<=":
            upper_bounds.append((key, 0))
        elif op == "<":
            upper_bounds.append((key, -1))
        elif op == ">=":
            lower_bounds.append((key, 0))
        elif op == ">":
            lower_bounds.append((key, 1))
        elif op == "~=":
            lower_bounds.append((key, 0))
            pv = parse_version(ver)
            if pv is not None and len(pv.release) >= 2:
                upper_bounds.append((_bumped_prefix_key(pv.epoch, pv.release[:-1]), -1))

    eff_lower_key, eff_lower_incl = max(lower_bounds) if lower_bounds else (min_key, -1)
    if exact_bounds:
        eff_upper_key, eff_upper_incl = min(exact_bounds)
        return (2, eff_upper_key, eff_upper_incl, eff_lower_key)
    if upper_bounds:
        eff_upper_key, eff_upper_incl = min(upper_bounds)
        return (2, eff_upper_key, eff_upper_incl, eff_lower_key)
    # Open-ended (>=X, >X, or !=X only): covers arbitrarily high future versions.
    return (3, eff_lower_key, eff_lower_incl, min_key)


__all__ = [
    "ATIF_V1_FORMAT",
    "ATIF_V2_EVENTS_FORMAT",
    "ATIF_V2_FORMAT",
    "FormatSpec",
    "ParsedVersion",
    "canonicalize_atif_spec",
    "canonicalize_version_specifier",
    "normalize_format_name",
    "parse_format_spec",
    "parse_version",
    "specifier_specificity",
    "specifier_version_rank",
    "validate_version_specifier",
    "version_matches",
    "version_sort_key",
]

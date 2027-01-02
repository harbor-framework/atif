"""Bidirectional lossless migration between ATIF v1.0–v1.8 and ATIF v2.0.

Implements :func:`upgrade_v1` (with forward ``continued_trajectory_ref`` chain resolution,
embedded & external subagent flattening, sandboxed ``media_root`` SHA-256 digesting,
promote-by-copy ``extra`` preservation under ``extensions["com.harborframework.v1"]``,
optional :class:`~atif.normalization.ActionNormalizer` enrichment, and Phase 3 hydration)
and :func:`downgrade_to_v1` (guaranteeing every returned :class:`atif.v1.Trajectory` passes
``atif.v1.Trajectory.model_validate`` while emitting ``migration-lossy-downgrade`` findings
whenever native v2.0 constructs cannot be represented natively in v1.x).

See ``spec/v2.0/references/v1-migration.md`` and ``conformance/v2/migration/README.md`` for
the full field mapping and ``com.harborframework.v1`` extension key contract.
"""

from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import stat
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, cast

from atif._optional import require_pydantic
from atif.errors import MigrationError
from atif.findings import Finding, Severity

require_pydantic("atif.migration")

from pydantic import ValidationError  # noqa: E402

from atif.hydration import _deep_copy_value, hydrate  # noqa: E402
from atif.normalization import ActionNormalizer, normalize_document_actions  # noqa: E402
from atif.v2.canonical_actions import (  # noqa: E402
    CanonicalAction,
    CanonicalMultiAction,
    CanonicalSubagent,
)
from atif.v2.documents import (  # noqa: E402
    DEFAULT_MAX_DELTA_DEPTH,
    AtifTrajectoriesDocument,
    TrajectoryWithSteps,
)
from atif.v2.extensions import V1_EXTENSION_NAMESPACE  # noqa: E402
from atif.v2.models import (  # noqa: E402
    Action,
    AgentMetadata,
    CompactionInfo,
    ContentPart,
    DocumentMeta,
    EnvironmentDefinition,
    FinalMetrics,
    MediaSource,
    ModelMetadata,
    ReasoningContent,
    Session,
    Step,
    StepMetrics,
    ToolDefinition,
    Trajectory,
    VcsInfo,
)
from atif.v2.primitives import WireModel, ts_key  # noqa: E402
from atif.v2.records import SessionRecord  # noqa: E402

if TYPE_CHECKING:
    from atif.v1.trajectory import Trajectory as V1Trajectory

FindingCallback = Callable[[Finding], None]
TrajectoryResolver = Callable[[str], "V1Trajectory | None"]

MAX_SUBAGENT_DEPTH = 64
MAX_CONTINUATION_SEGMENTS = 1024
MAX_MEDIA_BYTES = 64 * 1024 * 1024

_INT64_MAX = 2**63 - 1
_HASH_CHUNK_BYTES = 65_536

_VALID_V1_SCHEMA_VERSIONS: frozenset[str] = frozenset(f"ATIF-v1.{n}" for n in range(9))
_VALID_V1_SOURCES: frozenset[str] = frozenset({"system", "user", "agent"})
_VALID_V1_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)
_VALID_V1_AUDIO_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "audio/wav",
        "audio/mpeg",
        "audio/mp4",
        "audio/aac",
        "audio/ogg",
        "audio/flac",
        "audio/webm",
        "audio/aiff",
    }
)
_AUDIO_MEDIA_TYPE_ALIASES: dict[str, str] = {
    "audio/mp3": "audio/mpeg",
    "audio/mpga": "audio/mpeg",
    "audio/x-mpeg": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "audio/x-aac": "audio/aac",
    "audio/x-flac": "audio/flac",
    "audio/x-aiff": "audio/aiff",
}

_REMOTE_URI_PREFIXES: tuple[str, ...] = ("https://", "http://", "gs://", "s3://", "data:")

_CACHE_WRITE_ALIASES: tuple[str, ...] = (
    "cache_write_tokens",
    "cache_write_input_tokens",
    "cache_creation_input_tokens",
    "cache_creation_tokens",
)
_REASONING_TOKEN_ALIASES: tuple[str, ...] = (
    "reasoning_tokens",
    "reasoning_output_tokens",
    "thoughts_tokens",
    "thoughts",
)
_TOTAL_CACHE_WRITE_ALIASES: tuple[str, ...] = (
    "total_cache_write_tokens",
    "total_cache_write_input_tokens",
    "total_cache_creation_input_tokens",
    "total_cache_creation_tokens",
)
_TOTAL_REASONING_TOKEN_ALIASES: tuple[str, ...] = (
    "total_reasoning_tokens",
    "total_reasoning_output_tokens",
    "total_thoughts_tokens",
    "total_thoughts",
)

_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\Z", re.ASCII)
_ISO_DATETIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})"
    r"(?:[.,](\d+))?(?:([Zz])|([+-])(\d{2}):?(\d{2}))?\Z",
    re.ASCII,
)

V1SchemaVersion = Literal[
    "ATIF-v1.0",
    "ATIF-v1.1",
    "ATIF-v1.2",
    "ATIF-v1.3",
    "ATIF-v1.4",
    "ATIF-v1.5",
    "ATIF-v1.6",
    "ATIF-v1.7",
    "ATIF-v1.8",
]


def _emit(on_finding: FindingCallback | None, finding: Finding) -> None:
    if on_finding is not None:
        on_finding(finding)


def _is_nonneg_int64(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _INT64_MAX


def _is_nonneg_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _with_v1_ext(v1_ext: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    return {V1_EXTENSION_NAMESPACE: v1_ext} if v1_ext else None


def _get_v1_dict(extensions: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    if not isinstance(extensions, dict):
        return {}
    raw = extensions.get(V1_EXTENSION_NAMESPACE)
    return raw if isinstance(raw, dict) else {}


def _has_non_v1_extensions(extensions: dict[str, dict[str, Any]] | None) -> bool:
    if not isinstance(extensions, dict):
        return False
    return any(k != V1_EXTENSION_NAMESPACE for k in extensions)


def _format_utc_dt(utc_dt: datetime, frac_suffix: str) -> str:
    return (
        f"{utc_dt.year:04d}-{utc_dt.month:02d}-{utc_dt.day:02d}"
        f"T{utc_dt.hour:02d}:{utc_dt.minute:02d}:{utc_dt.second:02d}{frac_suffix}Z"
    )


def _normalize_timestamp_to_utc(raw: str) -> tuple[str, bool]:
    """Normalize an archival ATIF v1.x ISO 8601 timestamp to strict RFC 3339 UTC ``Z``.

    Returns ``(normalized_utc_z, was_naive)``. Preserves up to 9 fractional digits on the
    fast path without floating-point rounding, and falls back to
    :meth:`datetime.datetime.fromisoformat` for valid archival ISO 8601 forms accepted by
    :class:`atif.v1.Step` (e.g. minute/hour precision, basic compact dates, hour-only offsets,
    comma decimals, or whitespace before offsets). Raises :class:`MigrationError` on invalid
    or out-of-range dates/timestamps (including UTC conversion ``OverflowError``).
    """
    if type(raw) is not str:
        raise MigrationError(f"Step.timestamp must be a str, got {type(raw).__name__}")

    date_match = _DATE_ONLY_RE.match(raw)
    if date_match is not None:
        year, month, day = (int(g) for g in date_match.groups())
        try:
            datetime(year, month, day, tzinfo=UTC)
        except (ValueError, OverflowError) as exc:
            raise MigrationError(f"Invalid v1 date timestamp {raw!r}: {exc}") from exc
        return f"{year:04d}-{month:02d}-{day:02d}T00:00:00Z", True

    dt_match = _ISO_DATETIME_RE.match(raw)
    if dt_match is None:
        iso_input = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            parsed = datetime.fromisoformat(iso_input)
        except (ValueError, OverflowError) as exc:
            raise MigrationError(f"Invalid v1 ISO 8601 timestamp {raw!r}: {exc}") from exc
        if parsed.tzinfo is None:
            utc_dt = parsed.replace(tzinfo=UTC)
            was_naive = True
        else:
            try:
                utc_dt = parsed.astimezone(UTC)
            except (ValueError, OverflowError) as exc:
                raise MigrationError(
                    f"v1 ISO 8601 timestamp {raw!r} overflows UTC range: {exc}"
                ) from exc
            was_naive = False
        frac_suffix = f".{utc_dt.microsecond:06d}".rstrip("0") if utc_dt.microsecond else ""
        result = _format_utc_dt(utc_dt, frac_suffix)
        try:
            ts_key(result)
        except (ValueError, OverflowError) as exc:
            raise MigrationError(f"Invalid v1 ISO 8601 timestamp {raw!r}: {exc}") from exc
        return result, was_naive

    year_s, month_s, day_s, hh_s, mm_s, ss_s, frac, z_flag, off_sign, off_hh_s, off_mm_s = (
        dt_match.groups()
    )
    year, month, day = int(year_s), int(month_s), int(day_s)
    hour, minute, second = int(hh_s), int(mm_s), int(ss_s)
    frac_trimmed = frac[:9] if frac is not None else ""
    frac_suffix = f".{frac_trimmed}" if frac_trimmed else ""

    if z_flag is not None:
        tz = UTC
        was_naive = False
    elif off_sign is not None:
        off_hh = int(off_hh_s)
        off_mm = int(off_mm_s)
        if off_hh > 23 or off_mm > 59:
            raise MigrationError(f"Invalid timezone offset in v1 timestamp {raw!r}")
        delta = timedelta(hours=off_hh, minutes=off_mm)
        tz = timezone(-delta if off_sign == "-" else delta)
        was_naive = False
    else:
        tz = UTC
        was_naive = True

    if second == 60:
        try:
            base_59 = datetime(year, month, day, hour, minute, 59, tzinfo=tz).astimezone(UTC)
        except (ValueError, OverflowError) as exc:
            raise MigrationError(f"Invalid v1 leap-second timestamp {raw!r}: {exc}") from exc
        if base_59.hour != 23 or base_59.minute != 59:
            raise MigrationError(f"Invalid non-UTC-23:59 leap-second timestamp {raw!r}")
        candidate = (
            f"{base_59.year:04d}-{base_59.month:02d}-{base_59.day:02d}T23:59:60{frac_suffix}Z"
        )
        try:
            ts_key(candidate)
        except (ValueError, OverflowError) as exc:
            raise MigrationError(f"Invalid v1 timestamp {raw!r}: {exc}") from exc
        return candidate, was_naive

    try:
        utc_dt = datetime(year, month, day, hour, minute, second, tzinfo=tz).astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise MigrationError(f"Invalid v1 ISO 8601 timestamp {raw!r}: {exc}") from exc
    return _format_utc_dt(utc_dt, frac_suffix), was_naive


def _safe_v2_timestamp_to_utc_z(ts: str) -> str:
    """Convert any valid v2 RFC 3339 timestamp string to UTC ``Z`` preserving fractional digits."""
    try:
        normalized, _ = _normalize_timestamp_to_utc(ts)
        return normalized
    except MigrationError:
        return ts


def _ensure_v1_valid_timestamp(
    ts: str,
    *,
    trajectory_id: str,
    step_id: int,
    on_finding: FindingCallback | None,
) -> str | None:
    """Ensure ``ts`` passes ``atif.v1.Step``'s ``datetime.fromisoformat`` check."""
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return ts
    except ValueError:
        # Python's datetime rejects RFC 3339 leap second :60; clamp to :59 with a lossy notice.
        clamped = re.sub(r"T(\d\d:\d\d):60(\.\d+)?Z\Z", r"T\1:59\2Z", ts)
        if clamped != ts:
            try:
                datetime.fromisoformat(clamped.replace("Z", "+00:00"))
                _emit_lossy(
                    on_finding,
                    (
                        f"Clamped RFC 3339 leap-second timestamp {ts!r} to {clamped!r} "
                        "for Python datetime / ATIF v1 compatibility."
                    ),
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    field_path="timestamp",
                )
                return clamped
            except ValueError:
                pass
        _emit_lossy(
            on_finding,
            f"Dropped timestamp {ts!r} that could not be parsed by ATIF v1 Step.timestamp.",
            trajectory_id=trajectory_id,
            step_id=step_id,
            field_path="timestamp",
        )
        return None


_LINK_REPARSE_TAGS: frozenset[int] = frozenset(
    tag
    for tag in (
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0),
    )
    if tag
)


def _is_symlink_or_junction(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _hash_media_fd(
    file_fd: int,
    *,
    media_path: str,
    byte_cap: int,
) -> tuple[str | None, int | None]:
    st = os.fstat(file_fd)
    if not stat.S_ISREG(st.st_mode):
        return None, None
    if st.st_size > byte_cap:
        raise MigrationError(
            f"Media file {media_path!r} ({st.st_size} bytes) exceeds MAX_MEDIA_BYTES ({byte_cap})."
        )

    hasher = hashlib.sha256()
    total_bytes = 0
    while True:
        read_size = min(_HASH_CHUNK_BYTES, byte_cap - total_bytes + 1)
        chunk = os.read(file_fd, read_size)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > byte_cap:
            raise MigrationError(f"Media file {media_path!r} exceeds MAX_MEDIA_BYTES ({byte_cap}).")
        hasher.update(chunk)
    return f"urn:sha256:{hasher.hexdigest()}", total_bytes


def _open_sandboxed_media_fallback(
    media_root: Path,
    rel_parts: list[str],
    *,
    media_path: str,
) -> int | None:
    """Open a regular file beneath ``media_root`` on platforms without ``dir_fd`` (e.g. Windows)."""
    try:
        root_st = os.stat(media_root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MigrationError(f"Failed to open media_root {str(media_root)!r}: {exc}") from exc
    if not stat.S_ISDIR(root_st.st_mode):
        raise MigrationError(f"Failed to open media_root {str(media_root)!r}: not a directory.")

    resolved_root = media_root.resolve()
    cur = media_root
    for part in rel_parts[:-1]:
        cur = cur / part
        try:
            lst = os.lstat(cur)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise MigrationError(f"Failed to traverse media path {media_path!r}: {exc}") from exc
        if _is_symlink_or_junction(lst):
            raise MigrationError(
                f"Symlink component {part!r} in media path {media_path!r} "
                "is rejected under sandboxed media_root."
            )
        if not stat.S_ISDIR(lst.st_mode):
            return None

    leaf = rel_parts[-1]
    leaf_path = cur / leaf
    try:
        lst = os.lstat(leaf_path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise MigrationError(f"Failed to read media path {media_path!r}: {exc}") from exc
    if _is_symlink_or_junction(lst):
        raise MigrationError(
            f"Symlink leaf {leaf!r} in media path {media_path!r} "
            "is rejected under sandboxed media_root."
        )
    if not stat.S_ISREG(lst.st_mode):
        return None

    try:
        resolved_leaf = leaf_path.resolve(strict=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MigrationError(f"Failed to resolve media path {media_path!r}: {exc}") from exc
    if not resolved_leaf.is_relative_to(resolved_root):
        raise MigrationError(f"Media path {media_path!r} resolves outside sandboxed media_root.")

    leaf_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        file_fd = os.open(leaf_path, leaf_flags)
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
            raise MigrationError(
                f"Symlink leaf {leaf!r} in media path {media_path!r} "
                "is rejected under sandboxed media_root."
            ) from exc
        if exc.errno == errno.ENXIO:
            return None
        raise MigrationError(f"Failed to read media path {media_path!r}: {exc}") from exc

    try:
        fstat_res = os.fstat(file_fd)
        if not stat.S_ISREG(fstat_res.st_mode):
            os.close(file_fd)
            return None
        if not os.path.samestat(lst, fstat_res):
            raise MigrationError(f"Media path {media_path!r} changed concurrently while opening.")
    except BaseException:
        os.close(file_fd)
        raise
    return file_fd


def _resolve_sandboxed_media(
    media_path: str,
    media_root: Path,
    *,
    max_bytes: int | None = None,
) -> tuple[str | None, int | None]:
    """Resolve a local relative media path strictly beneath ``media_root`` and compute SHA-256.

    Leaves remote/inline URIs (``https://``, ``http://``, ``gs://``, ``s3://``, ``data:``)
    untouched. Rejects ``file:`` URIs, NUL bytes, absolute paths, Windows drive letters,
    ``..`` traversal segments, symlinks/junctions (via TOCTOU-free ``dir_fd`` + ``O_NOFOLLOW``
    traversal on POSIX and component-wise ``lstat`` + containment verification where ``dir_fd``
    is unavailable), and files exceeding ``MAX_MEDIA_BYTES`` with :class:`MigrationError`. Opens
    leaf paths with ``O_NONBLOCK`` before checking ``stat.S_ISREG`` so FIFOs never block.
    Returns ``(None, None)`` when a safe relative path does not exist or is not a regular file.
    """
    byte_cap = MAX_MEDIA_BYTES if max_bytes is None else max_bytes
    lower = media_path.lower()
    if lower.startswith(_REMOTE_URI_PREFIXES):
        return None, None
    if lower.startswith("file:"):
        raise MigrationError(
            f"Local file:// URI {media_path!r} is rejected under sandboxed media_root."
        )
    if "\x00" in media_path:
        raise MigrationError(f"Media path {media_path!r} contains a NUL byte.")
    if (
        media_path.startswith(("/", "\\"))
        or (len(media_path) >= 2 and media_path[0].isalpha() and media_path[1] == ":")
        or PurePosixPath(media_path).is_absolute()
        or Path(media_path).is_absolute()
    ):
        raise MigrationError(
            f"Absolute media path {media_path!r} is rejected under sandboxed media_root."
        )

    raw_parts = re.split(r"[/\\]", media_path)
    if ".." in raw_parts:
        raise MigrationError(
            f"Parent-directory traversal ('..') in media path {media_path!r} is rejected."
        )
    rel_parts = [part for part in raw_parts if part not in ("", ".")]
    if not rel_parts:
        raise MigrationError(
            f"Media path {media_path!r} does not identify a file beneath media_root."
        )

    if os.open not in os.supports_dir_fd:
        file_fd = _open_sandboxed_media_fallback(media_root, rel_parts, media_path=media_path)
        if file_fd is None:
            return None, None
        try:
            return _hash_media_fd(file_fd, media_path=media_path, byte_cap=byte_cap)
        finally:
            os.close(file_fd)

    dir_base_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_step_flags = dir_base_flags | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )

    try:
        cur_fd = os.open(media_root, dir_base_flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise MigrationError(f"Failed to open media_root {str(media_root)!r}: {exc}") from exc

    file_fd = None
    try:
        for part in rel_parts[:-1]:
            try:
                next_fd = os.open(part, dir_step_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                return None, None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
                    raise MigrationError(
                        f"Symlink component {part!r} in media path {media_path!r} "
                        "is rejected under sandboxed media_root."
                    ) from exc
                if exc.errno == errno.ENOTDIR:
                    try:
                        lst = os.lstat(part, dir_fd=cur_fd)
                    except OSError:
                        return None, None
                    if stat.S_ISLNK(lst.st_mode):
                        raise MigrationError(
                            f"Symlink component {part!r} in media path {media_path!r} "
                            "is rejected under sandboxed media_root."
                        ) from exc
                    return None, None
                raise MigrationError(
                    f"Failed to traverse media path {media_path!r}: {exc}"
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd

        leaf = rel_parts[-1]
        try:
            file_fd = os.open(leaf, leaf_flags, dir_fd=cur_fd)
        except (FileNotFoundError, IsADirectoryError):
            return None, None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
                raise MigrationError(
                    f"Symlink leaf {leaf!r} in media path {media_path!r} "
                    "is rejected under sandboxed media_root."
                ) from exc
            if exc.errno == errno.ENXIO:
                return None, None
            raise MigrationError(f"Failed to read media path {media_path!r}: {exc}") from exc

        return _hash_media_fd(file_fd, media_path=media_path, byte_cap=byte_cap)
    finally:
        if file_fd is not None:
            os.close(file_fd)
        os.close(cur_fd)


def _upgrade_content_part(
    part: Any,
    *,
    media_root: Path | None,
) -> ContentPart:
    if part.type == "text":
        return ContentPart(type="text", text=part.text if part.text is not None else "")

    src = part.source
    if src is None or not isinstance(src.path, str) or not src.path:
        raise MigrationError(f"v1 ContentPart(type={part.type!r}) requires a non-empty source.path")

    raw_media_type = src.media_type
    media_type = raw_media_type
    part_v1_ext: dict[str, Any] = {}
    if part.type == "audio" and isinstance(raw_media_type, str):
        lowered = raw_media_type.strip().lower()
        canonical = _AUDIO_MEDIA_TYPE_ALIASES.get(lowered, lowered)
        media_type = canonical
        if raw_media_type != canonical:
            part_v1_ext["original_media_type"] = raw_media_type

    digest: str | None = None
    size_bytes: int | None = None
    if media_root is not None:
        digest, size_bytes = _resolve_sandboxed_media(src.path, media_root)

    duration_sec = getattr(src, "duration_sec", None) if part.type == "audio" else None
    if duration_sec is not None and not _is_nonneg_finite_number(duration_sec):
        raise MigrationError(f"Invalid negative/non-finite audio duration_sec: {duration_sec!r}")

    media_source = MediaSource(
        digest=digest,
        uri=src.path,
        media_type=media_type,
        size_bytes=size_bytes,
        duration_sec=duration_sec,
    )
    return ContentPart(
        type=part.type,
        source=media_source,
        extensions=_with_v1_ext(part_v1_ext),
    )


def _upgrade_tool_definitions(
    tool_definitions: list[dict[str, Any]],
) -> list[ToolDefinition]:
    result: list[ToolDefinition] = []
    for idx, raw_td in enumerate(tool_definitions):
        td_copy = _deep_copy_value(raw_td)
        fn = td_copy.get("function") if td_copy.get("type") == "function" else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"]:
            name = fn["name"]
            raw_desc = fn.get("description")
            description = raw_desc if isinstance(raw_desc, str) else None
            raw_params = fn.get("parameters")
            input_schema = _deep_copy_value(raw_params) if isinstance(raw_params, dict) else None
            extra_outer = set(td_copy.keys()) - {"type", "function"}
            extra_inner = set(fn.keys()) - {"name", "description", "parameters"}
            nonstandard = (
                bool(extra_outer)
                or bool(extra_inner)
                or ("description" in fn and not isinstance(raw_desc, str))
                or ("parameters" in fn and not isinstance(raw_params, dict))
            )
            td_ext = {"raw_tool_definition": td_copy} if nonstandard else {}
            result.append(
                ToolDefinition(
                    name=name,
                    description=description,
                    input_schema=input_schema,
                    extensions=_with_v1_ext(td_ext),
                )
            )
        else:
            raw_name = td_copy.get("name")
            raw_type = td_copy.get("type")
            if isinstance(raw_name, str) and raw_name:
                name = raw_name
            elif isinstance(raw_type, str) and raw_type:
                name = raw_type
            else:
                name = f"tool-{idx}"
            result.append(
                ToolDefinition(
                    name=name,
                    extensions=_with_v1_ext({"raw_tool_definition": td_copy}),
                )
            )
    return result


def _upgrade_agent_and_environments(
    v1_agent: Any,
) -> tuple[AgentMetadata, list[EnvironmentDefinition]]:
    agent_v1_ext: dict[str, Any] = {}
    name = v1_agent.name
    if not name:
        name = "unknown"
        agent_v1_ext["original_agent_name"] = ""

    model = ModelMetadata(name=v1_agent.model_name) if v1_agent.model_name is not None else None
    system_instructions: str | None = None
    environments: list[EnvironmentDefinition] = []

    if v1_agent.extra is not None:
        extra_copy = _deep_copy_value(v1_agent.extra)
        agent_v1_ext["extra"] = extra_copy

        if isinstance(extra_copy.get("system_instructions"), str):
            system_instructions = extra_copy["system_instructions"]
        elif isinstance(extra_copy.get("instructions"), str):
            system_instructions = extra_copy["instructions"]

        cwd = extra_copy.get("cwd") if isinstance(extra_copy.get("cwd"), str) else None
        vcs: VcsInfo | None = None
        raw_git = extra_copy.get("git")
        if isinstance(raw_git, dict):
            vcs_kwargs: dict[str, Any] = {"system": "git"}
            for key in ("repo_uri", "root_dir", "branch", "commit"):
                val = raw_git.get(key)
                if isinstance(val, str):
                    vcs_kwargs[key] = val
            if type(raw_git.get("dirty")) is bool:
                vcs_kwargs["dirty"] = raw_git["dirty"]
            vcs = VcsInfo(**vcs_kwargs)
        if cwd is not None or vcs is not None:
            environments.append(EnvironmentDefinition(cwd=cwd, vcs=vcs))

    agent_kwargs: dict[str, Any] = {
        "name": name,
        "version": v1_agent.version,
        "model": model,
        "system_instructions": system_instructions,
    }
    if v1_agent.tool_definitions is not None:
        if len(v1_agent.tool_definitions) == 0:
            agent_v1_ext["empty_tool_definitions"] = True
        else:
            agent_kwargs["tools"] = _upgrade_tool_definitions(v1_agent.tool_definitions)
    if agent_v1_ext:
        agent_kwargs["extensions"] = {V1_EXTENSION_NAMESPACE: agent_v1_ext}

    return AgentMetadata(**agent_kwargs), environments


def _find_nonneg_int_alias(
    extra: dict[str, Any], aliases: tuple[str, ...]
) -> tuple[str, int] | None:
    for key in aliases:
        if key in extra:
            val = extra[key]
            if _is_nonneg_int64(val):
                return key, val
    return None


def _upgrade_step_metrics(
    v1_metrics: Any,
    *,
    trajectory_id: str,
    step_id: int,
    on_finding: FindingCallback | None,
) -> StepMetrics:
    for field_name in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        val = getattr(v1_metrics, field_name)
        if val is not None and not _is_nonneg_int64(val):
            raise MigrationError(
                f"Step {step_id} metrics.{field_name} must be a non-negative int64, got {val!r}"
            )
    if v1_metrics.cost_usd is not None and not _is_nonneg_finite_number(v1_metrics.cost_usd):
        raise MigrationError(
            f"Step {step_id} metrics.cost_usd must be a non-negative finite number, "
            f"got {v1_metrics.cost_usd!r}"
        )

    input_tokens = v1_metrics.prompt_tokens
    output_tokens = v1_metrics.completion_tokens
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_source: str | None = None
    v1_ext: dict[str, Any] = {}

    if v1_metrics.cached_tokens is not None:
        if input_tokens is None or v1_metrics.cached_tokens > input_tokens:
            v1_ext["unpromoted_cached_tokens"] = v1_metrics.cached_tokens
            reason = (
                "input_tokens is unset"
                if input_tokens is None
                else f"{v1_metrics.cached_tokens} exceeds input_tokens ({input_tokens})"
            )
            _emit(
                on_finding,
                Finding(
                    rule_id="migration-unpromoted-metric-alias",
                    severity=Severity.WARNING,
                    message=(
                        f"Skipped promoting metrics.cached_tokens={v1_metrics.cached_tokens} to "
                        f"cache_read_tokens because {reason}."
                    ),
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    field_path="metrics.cached_tokens",
                ),
            )
        else:
            cache_read_tokens = v1_metrics.cached_tokens

    if v1_metrics.extra is not None:
        extra_copy = _deep_copy_value(v1_metrics.extra)
        v1_ext["extra"] = extra_copy

        cw_match = _find_nonneg_int_alias(extra_copy, _CACHE_WRITE_ALIASES)
        if cw_match is not None:
            alias_key, cw_val = cw_match
            if input_tokens is None or (cache_read_tokens or 0) + cw_val > input_tokens:
                reason = (
                    "input_tokens is unset"
                    if input_tokens is None
                    else (
                        f"cache_read_tokens ({cache_read_tokens or 0}) + {cw_val} "
                        f"exceeds input_tokens ({input_tokens})"
                    )
                )
                _emit(
                    on_finding,
                    Finding(
                        rule_id="migration-unpromoted-metric-alias",
                        severity=Severity.WARNING,
                        message=(
                            f"Skipped promoting metrics.extra.{alias_key}={cw_val} to "
                            f"cache_write_tokens because {reason}."
                        ),
                        trajectory_id=trajectory_id,
                        step_id=step_id,
                        field_path=f"metrics.extra.{alias_key}",
                    ),
                )
            else:
                cache_write_tokens = cw_val

        rt_match = _find_nonneg_int_alias(extra_copy, _REASONING_TOKEN_ALIASES)
        if rt_match is not None:
            alias_key, rt_val = rt_match
            if output_tokens is None or rt_val > output_tokens:
                reason = (
                    "output_tokens is unset"
                    if output_tokens is None
                    else f"{rt_val} exceeds output_tokens ({output_tokens})"
                )
                _emit(
                    on_finding,
                    Finding(
                        rule_id="migration-unpromoted-metric-alias",
                        severity=Severity.WARNING,
                        message=(
                            f"Skipped promoting metrics.extra.{alias_key}={rt_val} to "
                            f"reasoning_tokens because {reason}."
                        ),
                        trajectory_id=trajectory_id,
                        step_id=step_id,
                        field_path=f"metrics.extra.{alias_key}",
                    ),
                )
            else:
                reasoning_tokens = rt_val

        raw_cs = extra_copy.get("cost_source")
        if isinstance(raw_cs, str) and raw_cs:
            cost_source = raw_cs

    kwargs: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": v1_metrics.cost_usd,
        "cost_source": cost_source,
        "extensions": _with_v1_ext(v1_ext),
    }
    if v1_metrics.prompt_token_ids is not None:
        kwargs["prompt_token_ids"] = list(v1_metrics.prompt_token_ids)
    if v1_metrics.completion_token_ids is not None:
        kwargs["completion_token_ids"] = list(v1_metrics.completion_token_ids)
    if v1_metrics.logprobs is not None:
        kwargs["logprobs"] = list(v1_metrics.logprobs)
    return StepMetrics(**kwargs)


def _upgrade_final_metrics(
    v1_fm: Any,
    *,
    trajectory_id: str,
    on_finding: FindingCallback | None,
) -> FinalMetrics:
    for field_name in ("total_prompt_tokens", "total_completion_tokens", "total_cached_tokens"):
        val = getattr(v1_fm, field_name)
        if val is not None and not _is_nonneg_int64(val):
            raise MigrationError(
                f"final_metrics.{field_name} must be a non-negative int64, got {val!r}"
            )
    if v1_fm.total_cost_usd is not None and not _is_nonneg_finite_number(v1_fm.total_cost_usd):
        raise MigrationError(
            f"final_metrics.total_cost_usd must be a non-negative finite number, "
            f"got {v1_fm.total_cost_usd!r}"
        )

    total_input = v1_fm.total_prompt_tokens
    total_output = v1_fm.total_completion_tokens
    total_cache_read: int | None = None
    total_cache_write: int | None = None
    total_reasoning: int | None = None
    total_duration_ms: float | None = None
    cost_source: str | None = None
    v1_ext: dict[str, Any] = {}

    if v1_fm.total_cached_tokens is not None:
        if total_input is None or v1_fm.total_cached_tokens > total_input:
            v1_ext["unpromoted_total_cached_tokens"] = v1_fm.total_cached_tokens
            reason = (
                "total_input_tokens is unset"
                if total_input is None
                else f"{v1_fm.total_cached_tokens} exceeds total_input_tokens ({total_input})"
            )
            _emit(
                on_finding,
                Finding(
                    rule_id="migration-unpromoted-metric-alias",
                    severity=Severity.WARNING,
                    message=(
                        f"Skipped promoting final_metrics.total_cached_tokens="
                        f"{v1_fm.total_cached_tokens} to total_cache_read_tokens because {reason}."
                    ),
                    trajectory_id=trajectory_id,
                    field_path="final_metrics.total_cached_tokens",
                ),
            )
        else:
            total_cache_read = v1_fm.total_cached_tokens

    if v1_fm.extra is not None:
        extra_copy = _deep_copy_value(v1_fm.extra)
        v1_ext["extra"] = extra_copy

        cw_match = _find_nonneg_int_alias(extra_copy, _TOTAL_CACHE_WRITE_ALIASES)
        if cw_match is not None:
            alias_key, cw_val = cw_match
            if total_input is None or (total_cache_read or 0) + cw_val > total_input:
                reason = (
                    "total_input_tokens is unset"
                    if total_input is None
                    else (
                        f"total_cache_read_tokens ({total_cache_read or 0}) + {cw_val} "
                        f"exceeds total_input_tokens ({total_input})"
                    )
                )
                _emit(
                    on_finding,
                    Finding(
                        rule_id="migration-unpromoted-metric-alias",
                        severity=Severity.WARNING,
                        message=(
                            f"Skipped promoting final_metrics.extra.{alias_key}={cw_val} to "
                            f"total_cache_write_tokens because {reason}."
                        ),
                        trajectory_id=trajectory_id,
                        field_path=f"final_metrics.extra.{alias_key}",
                    ),
                )
            else:
                total_cache_write = cw_val

        rt_match = _find_nonneg_int_alias(extra_copy, _TOTAL_REASONING_TOKEN_ALIASES)
        if rt_match is not None:
            alias_key, rt_val = rt_match
            if total_output is None or rt_val > total_output:
                reason = (
                    "total_output_tokens is unset"
                    if total_output is None
                    else f"{rt_val} exceeds total_output_tokens ({total_output})"
                )
                _emit(
                    on_finding,
                    Finding(
                        rule_id="migration-unpromoted-metric-alias",
                        severity=Severity.WARNING,
                        message=(
                            f"Skipped promoting final_metrics.extra.{alias_key}={rt_val} to "
                            f"total_reasoning_tokens because {reason}."
                        ),
                        trajectory_id=trajectory_id,
                        field_path=f"final_metrics.extra.{alias_key}",
                    ),
                )
            else:
                total_reasoning = rt_val

        raw_dur = extra_copy.get("total_duration_ms")
        if _is_nonneg_finite_number(raw_dur):
            total_duration_ms = float(raw_dur)

        raw_cs = extra_copy.get("cost_source")
        if isinstance(raw_cs, str) and raw_cs:
            cost_source = raw_cs

    return FinalMetrics(
        total_input_tokens=total_input,
        total_output_tokens=total_output,
        total_cache_read_tokens=total_cache_read,
        total_cache_write_tokens=total_cache_write,
        total_reasoning_tokens=total_reasoning,
        total_cost_usd=v1_fm.total_cost_usd,
        cost_source=cost_source,
        total_steps=v1_fm.total_steps,
        total_duration_ms=total_duration_ms,
        extensions=_with_v1_ext(v1_ext),
    )


def _dump_v1_subagent_ref(ref: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if ref.trajectory_id is not None:
        out["trajectory_id"] = ref.trajectory_id
    if ref.session_id is not None:
        out["session_id"] = ref.session_id
    if ref.trajectory_path is not None:
        out["trajectory_path"] = ref.trajectory_path
    if ref.extra is not None:
        out["extra"] = _deep_copy_value(ref.extra)
    return out


def _extract_agent_name_from_ref(ref: Any) -> str | None:
    if not isinstance(ref.extra, dict):
        return None
    for key in ("agent_name", "subagent_type"):
        val = ref.extra.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _extract_step_message_text(message: Any) -> str | None:
    if isinstance(message, str):
        return message if message else None
    if isinstance(message, list):
        chunks = [p.text for p in message if p.type == "text" and isinstance(p.text, str)]
        joined = "".join(chunks)
        return joined if joined else None
    return None


def _extract_obs_result_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content if content else None
    if isinstance(content, list):
        chunks = [p.text for p in content if p.type == "text" and isinstance(p.text, str)]
        joined = "".join(chunks)
        return joined if joined else None
    return None


def _allocate_unique_action_id(
    preferred: str,
    *,
    step_id: int,
    used_action_ids: set[str],
    default_prefix: str,
) -> tuple[str, bool]:
    if preferred and preferred not in used_action_ids:
        used_action_ids.add(preferred)
        return preferred, False
    base = f"{step_id}:{preferred}" if preferred else f"{step_id}:{default_prefix}"
    candidate = base
    suffix = 2
    while candidate in used_action_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used_action_ids.add(candidate)
    return candidate, True


def _allocate_synthetic_obs_id(step_id: int, obs_index: int, used_action_ids: set[str]) -> str:
    base = f"{step_id}-obs-{obs_index}"
    candidate = base
    suffix = 2
    while candidate in used_action_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used_action_ids.add(candidate)
    return candidate


@dataclass
class _UpgradeContext:
    resolver: TrajectoryResolver | None
    media_root: Path | None
    on_finding: FindingCallback | None
    used_trajectory_ids: set[str] = field(default_factory=set)
    session_order: list[str] = field(default_factory=list)
    seen_sessions: set[str] = field(default_factory=set)
    trajectories: list[TrajectoryWithSteps] = field(default_factory=list)
    resolved_external_children: dict[tuple[str, str | None], str] = field(default_factory=dict)

    def _call_resolver(self, ref: str) -> Any | None:
        if self.resolver is None:
            return None
        resolved = self.resolver(ref)
        if resolved is None:
            return None
        from atif.v1.trajectory import Trajectory as V1TrajectoryCls

        if not isinstance(resolved, V1TrajectoryCls):
            raise MigrationError(
                f"resolver({ref!r}) must return atif.v1.Trajectory or None, "
                f"got {type(resolved).__name__}"
            )
        return resolved

    def register_session(self, session_id: str | None) -> None:
        if session_id and session_id not in self.seen_sessions:
            self.seen_sessions.add(session_id)
            self.session_order.append(session_id)

    def allocate_child_trajectory_id(
        self,
        preferred: str | None,
        *,
        parent_id: str,
        sub_index: int,
    ) -> tuple[str, bool]:
        if not preferred:
            base = f"{parent_id}#sub-{sub_index}"
            candidate = base
            suffix = 2
            while candidate in self.used_trajectory_ids:
                candidate = f"{base}-{suffix}"
                suffix += 1
            self.used_trajectory_ids.add(candidate)
            return candidate, False
        if preferred not in self.used_trajectory_ids:
            self.used_trajectory_ids.add(preferred)
            return preferred, False
        base = f"{parent_id}:{preferred}"
        candidate = base
        suffix = 2
        while candidate in self.used_trajectory_ids:
            candidate = f"{base}-{suffix}"
            suffix += 1
        self.used_trajectory_ids.add(candidate)
        return candidate, True

    def collect_continuation_chain(
        self,
        head: Any,
        *,
        owner_tid: str,
        active_ext_refs: frozenset[str],
        active_obj_ids: frozenset[int],
    ) -> tuple[list[Any], str | None, frozenset[str], frozenset[int]]:
        """Follow forward ``continued_trajectory_ref`` edges with cycle detection."""
        segments: list[Any] = [head]
        visited_refs: set[str] = set(active_ext_refs)
        visited_obj_ids: set[int] = set(active_obj_ids) | {id(head)}
        head_by_next_ref: dict[str, dict[str, Any]] = {}
        if head.continued_trajectory_ref:
            head_by_next_ref[head.continued_trajectory_ref] = head.to_json_dict()

        unresolved_tail_ref: str | None = None
        current = head
        while current.continued_trajectory_ref is not None:
            ref = current.continued_trajectory_ref
            if not ref:
                _emit(
                    self.on_finding,
                    Finding(
                        rule_id="migration-unresolved-external-ref",
                        severity=Severity.WARNING,
                        message="Encountered empty continued_trajectory_ref string ('').",
                        trajectory_id=owner_tid,
                        field_path="continued_trajectory_ref",
                    ),
                )
                unresolved_tail_ref = ref
                break
            if len(segments) >= MAX_CONTINUATION_SEGMENTS:
                raise MigrationError(
                    f"Continuation chain for trajectory {owner_tid!r} exceeds "
                    f"MAX_CONTINUATION_SEGMENTS ({MAX_CONTINUATION_SEGMENTS})."
                )
            if ref in visited_refs:
                _emit(
                    self.on_finding,
                    Finding(
                        rule_id="migration-continuation-cycle",
                        severity=Severity.WARNING,
                        message=(
                            f"Detected cycle on continued_trajectory_ref {ref!r}; "
                            "stopped following continuation chain."
                        ),
                        trajectory_id=owner_tid,
                        field_path="continued_trajectory_ref",
                    ),
                )
                unresolved_tail_ref = ref
                break

            if self.resolver is None:
                _emit(
                    self.on_finding,
                    Finding(
                        rule_id="migration-unresolved-external-ref",
                        severity=Severity.WARNING,
                        message=(
                            f"Could not resolve continued_trajectory_ref {ref!r} "
                            "(no resolver supplied)."
                        ),
                        trajectory_id=owner_tid,
                        field_path="continued_trajectory_ref",
                    ),
                )
                unresolved_tail_ref = ref
                break

            next_traj = self._call_resolver(ref)
            if next_traj is None:
                _emit(
                    self.on_finding,
                    Finding(
                        rule_id="migration-unresolved-external-ref",
                        severity=Severity.WARNING,
                        message=(f"Resolver returned None for continued_trajectory_ref {ref!r}."),
                        trajectory_id=owner_tid,
                        field_path="continued_trajectory_ref",
                    ),
                )
                unresolved_tail_ref = ref
                break

            next_next_ref = next_traj.continued_trajectory_ref
            is_obj_cycle = id(next_traj) in visited_obj_ids
            is_root_echo_cycle = (
                next_next_ref is not None
                and next_next_ref in head_by_next_ref
                and next_traj.to_json_dict() == head_by_next_ref[next_next_ref]
            )
            if is_obj_cycle or is_root_echo_cycle:
                _emit(
                    self.on_finding,
                    Finding(
                        rule_id="migration-continuation-cycle",
                        severity=Severity.WARNING,
                        message=(
                            f"Detected cycle resolving continued_trajectory_ref {ref!r}; "
                            "stopped following continuation chain."
                        ),
                        trajectory_id=owner_tid,
                        field_path="continued_trajectory_ref",
                    ),
                )
                unresolved_tail_ref = ref
                break

            visited_refs.add(ref)
            visited_obj_ids.add(id(next_traj))
            if next_next_ref:
                head_by_next_ref[next_next_ref] = next_traj.to_json_dict()
            segments.append(next_traj)
            current = next_traj

        return segments, unresolved_tail_ref, frozenset(visited_refs), frozenset(visited_obj_ids)

    def upgrade_trajectory(
        self,
        v1_traj: Any,
        *,
        tid: str,
        session_id: str | None,
        omitted_session_id: bool,
        omitted_trajectory_id: bool,
        original_trajectory_id: str | None,
        parent_trajectory_id: str | None,
        parent_reason: str | None,
        parent_action_id: str | None,
        parent_step_id: int | None,
        embedded_subagent: bool,
        embedded_subagent_index: int | None,
        embedded_segment_index: int | None,
        external_trajectory_path: str | None,
        active_ext_refs: frozenset[str],
        active_obj_ids: frozenset[int],
        depth: int = 0,
    ) -> TrajectoryWithSteps:
        if depth > MAX_SUBAGENT_DEPTH:
            raise MigrationError(
                f"Subagent nesting depth exceeds MAX_SUBAGENT_DEPTH ({MAX_SUBAGENT_DEPTH}) "
                f"at trajectory {tid!r}."
            )
        self.register_session(session_id)
        segments, unresolved_tail_ref, chain_ext_refs, chain_obj_ids = (
            self.collect_continuation_chain(
                v1_traj,
                owner_tid=tid,
                active_ext_refs=active_ext_refs,
                active_obj_ids=active_obj_ids,
            )
        )
        is_chain = len(segments) > 1
        head = segments[0]

        agent_meta, environments = _upgrade_agent_and_environments(head.agent)

        v2_steps: list[Step] = []
        used_action_ids: set[str] = set()
        spawned_children: list[tuple[Any, dict[str, Any]]] = []
        next_sub_index = 0
        segment_descriptors: list[dict[str, Any]] = []
        next_step_id = 1

        for seg_idx, seg in enumerate(segments):
            embedded_by_id: dict[str, tuple[int, Any]] = {}
            consumed_embedded: set[int] = set()
            if seg.subagent_trajectories:
                for emb_idx, emb_sub in enumerate(seg.subagent_trajectories):
                    if emb_sub.trajectory_id is not None:
                        embedded_by_id[emb_sub.trajectory_id] = (emb_idx, emb_sub)

            seg_first_v2_step_id: int | None = None
            seg_last_v2_step_id: int | None = None
            dropped_copied: list[dict[str, Any]] = []
            has_successor = seg_idx < len(segments) - 1

            for orig_step_pos, v1_step in enumerate(seg.steps):
                # Drop duplicate `is_copied_context` steps when predecessor is present in the chain.
                if seg_idx > 0 and v1_step.is_copied_context is True:
                    dropped_copied.append(
                        {
                            "index": orig_step_pos,
                            "step": v1_step.model_dump(exclude_none=True, mode="json"),
                        }
                    )
                    continue

                step_id = next_step_id
                next_step_id += 1
                if seg_first_v2_step_id is None:
                    seg_first_v2_step_id = step_id
                seg_last_v2_step_id = step_id

                step_v1_ext: dict[str, Any] = {}
                if v1_step.llm_call_count is not None:
                    step_v1_ext["llm_call_count"] = v1_step.llm_call_count

                start_time: str | None = None
                end_time: str | None = None
                if v1_step.timestamp is not None:
                    norm_ts, was_naive = _normalize_timestamp_to_utc(v1_step.timestamp)
                    if was_naive:
                        _emit(
                            self.on_finding,
                            Finding(
                                rule_id="migration-naive-timestamp",
                                severity=Severity.WARNING,
                                message=(
                                    f"Step {step_id} timestamp {v1_step.timestamp!r} lacked a "
                                    f"timezone offset; assumed UTC ({norm_ts!r})."
                                ),
                                trajectory_id=tid,
                                step_id=step_id,
                                field_path="timestamp",
                            ),
                        )
                    if norm_ts != v1_step.timestamp:
                        step_v1_ext["original_timestamp"] = v1_step.timestamp
                    start_time = norm_ts
                    end_time = norm_ts

                raw_cm: dict[str, Any] | None = None
                if v1_step.extra is not None:
                    step_extra_copy = _deep_copy_value(v1_step.extra)
                    step_v1_ext["extra"] = step_extra_copy
                    raw_end = step_extra_copy.get("end_time")
                    if isinstance(raw_end, str) and raw_end:
                        try:
                            norm_end, end_naive = _normalize_timestamp_to_utc(raw_end)
                            if end_naive:
                                _emit(
                                    self.on_finding,
                                    Finding(
                                        rule_id="migration-naive-timestamp",
                                        severity=Severity.WARNING,
                                        message=(
                                            f"Step {step_id} extra.end_time {raw_end!r} lacked a "
                                            f"timezone offset; assumed UTC ({norm_end!r})."
                                        ),
                                        trajectory_id=tid,
                                        step_id=step_id,
                                        field_path="extra.end_time",
                                    ),
                                )
                            end_time = norm_end
                        except MigrationError:
                            pass
                    if isinstance(step_extra_copy.get("context_management"), dict):
                        raw_cm = step_extra_copy["context_management"]

                orig_traj_id: str | None = None
                orig_traj_reason: str | None = None
                if v1_step.is_copied_context is True:
                    orig_traj_id = parent_trajectory_id if parent_trajectory_id else "(unknown)"
                    orig_traj_reason = parent_reason if parent_reason else "continuation"

                step_model: ModelMetadata | None = None
                if v1_step.model_name is not None or v1_step.reasoning_effort is not None:
                    model_kwargs: dict[str, Any] = {}
                    if v1_step.model_name is not None:
                        model_kwargs["name"] = v1_step.model_name
                    re_val = v1_step.reasoning_effort
                    if isinstance(re_val, str):
                        model_kwargs["reasoning_effort"] = re_val
                    elif _is_nonneg_finite_number(re_val):
                        model_kwargs["reasoning_budget"] = float(re_val)
                    elif re_val is not None:
                        step_v1_ext["raw_reasoning_effort"] = re_val
                    if model_kwargs:
                        step_model = ModelMetadata(**model_kwargs)

                content_parts: list[ContentPart] = []
                if v1_step.reasoning_content is not None:
                    content_parts.append(
                        ContentPart(
                            type="reasoning",
                            reasoning=ReasoningContent(text=v1_step.reasoning_content),
                        )
                    )
                if isinstance(v1_step.message, str):
                    step_v1_ext["message_was_string"] = True
                    # Omit empty text part on tool-only agent steps (H7).
                    if not (
                        v1_step.message == ""
                        and v1_step.source == "agent"
                        and bool(v1_step.tool_calls)
                    ):
                        content_parts.append(ContentPart(type="text", text=v1_step.message))
                else:
                    if len(v1_step.message) == 0 or all(p.type == "text" for p in v1_step.message):
                        step_v1_ext["message_was_string"] = False
                    for part in v1_step.message:
                        content_parts.append(
                            _upgrade_content_part(part, media_root=self.media_root)
                        )

                # Separate observation results into tool-call-matched vs null-source_call_id.
                obs_results = list(v1_step.observation.results) if v1_step.observation else []
                if v1_step.observation is not None and not obs_results:
                    step_v1_ext["empty_observation"] = True
                if v1_step.tool_calls is not None and len(v1_step.tool_calls) == 0:
                    step_v1_ext["empty_tool_calls"] = True

                results_by_call_id: dict[str, list[tuple[int, Any]]] = {}
                null_source_results: list[tuple[int, Any]] = []
                for res_idx, res in enumerate(obs_results):
                    if res.source_call_id is None:
                        null_source_results.append((res_idx, res))
                    else:
                        results_by_call_id.setdefault(res.source_call_id, []).append((res_idx, res))

                null_has_subagent_ref = any(
                    bool(res.subagent_trajectory_ref) for _, res in null_source_results
                )
                is_chain_handoff_step = (
                    has_successor and orig_step_pos == len(seg.steps) - 1 and null_has_subagent_ref
                )
                is_compaction_step = raw_cm is not None or is_chain_handoff_step
                fold_null_obs_into_compaction = (
                    is_compaction_step and v1_step.source == "system" and null_has_subagent_ref
                )

                def _resolve_subagent_ref(
                    ref: Any,
                    *,
                    child_reason: str,
                    child_parent_action_id: str | None,
                    child_step_id: int,
                    emb_lookup: dict[str, tuple[int, Any]] = embedded_by_id,
                    emb_consumed: set[int] = consumed_embedded,
                    cur_seg_idx: int = seg_idx,
                ) -> tuple[str | None, CanonicalSubagent]:
                    nonlocal next_sub_index
                    resolved_tid: str | None = None

                    if ref.trajectory_id and ref.trajectory_id in emb_lookup:
                        emb_idx, emb_sub = emb_lookup[ref.trajectory_id]
                        if emb_idx not in emb_consumed:
                            emb_consumed.add(emb_idx)
                            child_tid, was_renamed = self.allocate_child_trajectory_id(
                                emb_sub.trajectory_id,
                                parent_id=tid,
                                sub_index=next_sub_index,
                            )
                            next_sub_index += 1
                            child_sid = emb_sub.session_id if emb_sub.session_id else session_id
                            child_omitted_sid = emb_sub.session_id is None
                            spawned_children.append(
                                (
                                    emb_sub,
                                    {
                                        "tid": child_tid,
                                        "session_id": child_sid,
                                        "omitted_session_id": child_omitted_sid,
                                        "omitted_trajectory_id": emb_sub.trajectory_id is None,
                                        "original_trajectory_id": (
                                            emb_sub.trajectory_id if was_renamed else None
                                        ),
                                        "parent_trajectory_id": tid,
                                        "parent_reason": child_reason,
                                        "parent_action_id": child_parent_action_id,
                                        "parent_step_id": child_step_id,
                                        "embedded_subagent": True,
                                        "embedded_subagent_index": emb_idx,
                                        "embedded_segment_index": (
                                            cur_seg_idx if is_chain else None
                                        ),
                                        "external_trajectory_path": None,
                                        "active_ext_refs": chain_ext_refs,
                                        "active_obj_ids": chain_obj_ids,
                                    },
                                )
                            )
                            resolved_tid = child_tid
                        else:
                            # Already spawned by an earlier ref in the same segment; find its ID.
                            for existing_sub, meta_kwargs in spawned_children:
                                if existing_sub is emb_sub:
                                    resolved_tid = meta_kwargs["tid"]
                                    break
                    elif ref.trajectory_path:
                        ext_path = ref.trajectory_path
                        if ext_path in chain_ext_refs:
                            _emit(
                                self.on_finding,
                                Finding(
                                    rule_id="migration-continuation-cycle",
                                    severity=Severity.WARNING,
                                    message=(
                                        f"Detected cycle on external subagent trajectory_path "
                                        f"{ext_path!r}; stopped expanding recursive subagent."
                                    ),
                                    trajectory_id=tid,
                                    step_id=child_step_id,
                                    action_id=child_parent_action_id,
                                    field_path="observation.results.subagent_trajectory_ref.trajectory_path",
                                ),
                            )
                        elif self.resolver is None:
                            _emit(
                                self.on_finding,
                                Finding(
                                    rule_id="migration-unresolved-external-ref",
                                    severity=Severity.WARNING,
                                    message=(
                                        f"Could not resolve subagent trajectory_path {ext_path!r} "
                                        "(no resolver supplied)."
                                    ),
                                    trajectory_id=tid,
                                    step_id=child_step_id,
                                    action_id=child_parent_action_id,
                                    field_path="observation.results.subagent_trajectory_ref.trajectory_path",
                                ),
                            )
                        else:
                            ext_sub = self._call_resolver(ext_path)
                            if ext_sub is None:
                                _emit(
                                    self.on_finding,
                                    Finding(
                                        rule_id="migration-unresolved-external-ref",
                                        severity=Severity.WARNING,
                                        message=(
                                            f"Resolver returned None for subagent "
                                            f"trajectory_path {ext_path!r}."
                                        ),
                                        trajectory_id=tid,
                                        step_id=child_step_id,
                                        action_id=child_parent_action_id,
                                        field_path="observation.results.subagent_trajectory_ref.trajectory_path",
                                    ),
                                )
                            elif id(ext_sub) in chain_obj_ids:
                                _emit(
                                    self.on_finding,
                                    Finding(
                                        rule_id="migration-continuation-cycle",
                                        severity=Severity.WARNING,
                                        message=(
                                            f"Detected cycle resolving external subagent "
                                            f"trajectory_path {ext_path!r}."
                                        ),
                                        trajectory_id=tid,
                                        step_id=child_step_id,
                                        action_id=child_parent_action_id,
                                        field_path="observation.results.subagent_trajectory_ref.trajectory_path",
                                    ),
                                )
                            else:
                                pref_tid = (
                                    ref.trajectory_id or ext_sub.trajectory_id or ext_sub.session_id
                                )
                                ext_key = (ext_path, pref_tid)
                                existing_tid = self.resolved_external_children.get(ext_key)
                                if existing_tid is not None:
                                    resolved_tid = existing_tid
                                else:
                                    child_tid, was_renamed = self.allocate_child_trajectory_id(
                                        pref_tid,
                                        parent_id=tid,
                                        sub_index=next_sub_index,
                                    )
                                    next_sub_index += 1
                                    child_sid = (
                                        ext_sub.session_id if ext_sub.session_id else session_id
                                    )
                                    child_omitted_sid = ext_sub.session_id is None
                                    self.resolved_external_children[ext_key] = child_tid
                                    spawned_children.append(
                                        (
                                            ext_sub,
                                            {
                                                "tid": child_tid,
                                                "session_id": child_sid,
                                                "omitted_session_id": child_omitted_sid,
                                                "omitted_trajectory_id": (
                                                    ext_sub.trajectory_id is None
                                                ),
                                                "original_trajectory_id": (
                                                    ext_sub.trajectory_id
                                                    if (was_renamed and ext_sub.trajectory_id)
                                                    else None
                                                ),
                                                "parent_trajectory_id": tid,
                                                "parent_reason": child_reason,
                                                "parent_action_id": child_parent_action_id,
                                                "parent_step_id": child_step_id,
                                                "embedded_subagent": False,
                                                "embedded_subagent_index": None,
                                                "embedded_segment_index": None,
                                                "external_trajectory_path": ext_path,
                                                "active_ext_refs": chain_ext_refs | {ext_path},
                                                "active_obj_ids": chain_obj_ids,
                                            },
                                        )
                                    )
                                    resolved_tid = child_tid

                    canonical_sub = CanonicalSubagent(
                        trajectory_id=resolved_tid or (ref.trajectory_id or None),
                        uri=ref.trajectory_path or None,
                        agent_name=_extract_agent_name_from_ref(ref),
                    )
                    return resolved_tid, canonical_sub

                actions: list[Action] = []
                action_result_indices: list[tuple[Action, list[int]]] = []

                def _build_canonical_from_refs(
                    refs: list[Any],
                    *,
                    owner_action_id: str,
                    owner_step_id: int,
                ) -> CanonicalAction | None:
                    if not refs:
                        return None
                    sub_actions: list[CanonicalAction] = []
                    for ref in refs:
                        _, canonical_sub = _resolve_subagent_ref(
                            ref,
                            child_reason="subagent",
                            child_parent_action_id=owner_action_id,
                            child_step_id=owner_step_id,
                        )
                        sub_actions.append(CanonicalAction(type="subagent", subagent=canonical_sub))
                    if len(sub_actions) == 1:
                        return sub_actions[0]
                    return CanonicalAction(
                        type="multi",
                        multi=CanonicalMultiAction(actions=sub_actions),
                    )

                def _append_obs_content(target: list[ContentPart], content: Any) -> int:
                    if content is None:
                        return 0
                    if isinstance(content, str):
                        target.append(ContentPart(type="text", text=content))
                        return 1
                    before = len(target)
                    for cp in content:
                        target.append(_upgrade_content_part(cp, media_root=self.media_root))
                    return len(target) - before

                for tc in v1_step.tool_calls or ():
                    action_id, was_uniquified = _allocate_unique_action_id(
                        tc.tool_call_id,
                        step_id=step_id,
                        used_action_ids=used_action_ids,
                        default_prefix="call",
                    )
                    content_parts.append(ContentPart(type="action", action_id=action_id))

                    action_v1_ext: dict[str, Any] = {}
                    if was_uniquified:
                        action_v1_ext["original_tool_call_id"] = tc.tool_call_id
                    fn_name = tc.function_name
                    if not fn_name:
                        fn_name = "unnamed_tool"
                        action_v1_ext["original_function_name"] = ""
                    if tc.extra is not None:
                        action_v1_ext["tool_call_extra"] = _deep_copy_value(tc.extra)

                    matched = results_by_call_id.pop(tc.tool_call_id, [])
                    output_parts: list[ContentPart] = []
                    all_refs: list[Any] = []
                    matched_indices: list[int] = []

                    if len(matched) == 1:
                        res_idx, res = matched[0]
                        matched_indices.append(res_idx)
                        _append_obs_content(output_parts, res.content)
                        if isinstance(res.content, str):
                            action_v1_ext["observation_content_was_string"] = True
                        elif isinstance(res.content, list):
                            if len(res.content) == 0:
                                action_v1_ext["observation_content_was_empty_list"] = True
                            elif all(p.type == "text" for p in res.content):
                                action_v1_ext["observation_content_was_string"] = False
                        if res.subagent_trajectory_ref:
                            all_refs.extend(res.subagent_trajectory_ref)
                            action_v1_ext["subagent_trajectory_ref"] = [
                                _dump_v1_subagent_ref(r) for r in res.subagent_trajectory_ref
                            ]
                        if res.extra is not None:
                            action_v1_ext["observation_extra"] = _deep_copy_value(res.extra)
                        if (
                            res.content is None
                            and not res.subagent_trajectory_ref
                            and res.extra is None
                        ):
                            action_v1_ext["has_empty_observation_result"] = True
                    elif len(matched) > 1:
                        obs_descriptors: list[dict[str, Any]] = []
                        for res_idx, res in matched:
                            matched_indices.append(res_idx)
                            part_count = _append_obs_content(output_parts, res.content)
                            if res.content is None:
                                content_kind = "none"
                            elif isinstance(res.content, str):
                                content_kind = "string"
                            else:
                                content_kind = "parts"
                            desc: dict[str, Any] = {
                                "result_index": res_idx,
                                "part_count": part_count,
                                "content_kind": content_kind,
                            }
                            if res.subagent_trajectory_ref:
                                all_refs.extend(res.subagent_trajectory_ref)
                                desc["subagent_trajectory_ref"] = [
                                    _dump_v1_subagent_ref(r) for r in res.subagent_trajectory_ref
                                ]
                            if res.extra is not None:
                                desc["extra"] = _deep_copy_value(res.extra)
                            obs_descriptors.append(desc)
                        action_v1_ext["observation_results"] = obs_descriptors

                    canonical = _build_canonical_from_refs(
                        all_refs,
                        owner_action_id=action_id,
                        owner_step_id=step_id,
                    )
                    action_kwargs: dict[str, Any] = {
                        "action_id": action_id,
                        "name": fn_name,
                        "arguments": _deep_copy_value(tc.arguments),
                        "canonical": canonical,
                        "extensions": _with_v1_ext(action_v1_ext),
                    }
                    if output_parts:
                        action_kwargs["output"] = output_parts
                    act = Action(**action_kwargs)
                    actions.append(act)
                    if matched_indices:
                        action_result_indices.append((act, matched_indices))

                # Build CompactionInfo if this step is a compaction or handoff boundary step.
                compaction: CompactionInfo | None = None
                if is_compaction_step:
                    comp_v1_ext: dict[str, Any] = {}
                    raw_trigger = raw_cm.get("type") if raw_cm else None
                    if is_chain_handoff_step and (
                        not isinstance(raw_trigger, str)
                        or not raw_trigger
                        or raw_trigger == "compaction"
                    ):
                        trigger: str | None = "subagent_handoff"
                    elif isinstance(raw_trigger, str) and raw_trigger:
                        trigger = raw_trigger
                    else:
                        trigger = None

                    raw_boundary = raw_cm.get("boundary") if raw_cm else None
                    if isinstance(raw_boundary, str) and raw_boundary:
                        boundary: str | None = raw_boundary
                    elif is_chain_handoff_step:
                        boundary = "replace"
                    else:
                        boundary = None

                    tokens_before = (
                        raw_cm["tokens_before"]
                        if raw_cm and _is_nonneg_int64(raw_cm.get("tokens_before"))
                        else None
                    )
                    tokens_after = (
                        raw_cm["tokens_after"]
                        if raw_cm and _is_nonneg_int64(raw_cm.get("tokens_after"))
                        else None
                    )

                    comp_step_start: int | None = None
                    comp_step_end: int | None = None
                    if (
                        is_chain_handoff_step
                        and seg_first_v2_step_id is not None
                        and step_id > seg_first_v2_step_id
                    ):
                        comp_step_start = seg_first_v2_step_id
                        comp_step_end = step_id - 1

                    summary: str | None = None
                    if raw_cm and isinstance(raw_cm.get("summary"), str):
                        summary = raw_cm["summary"]

                    comp_trajectory_id: str | None = None
                    if fold_null_obs_into_compaction:
                        raw_sub_refs: list[dict[str, Any]] = []
                        obs_text: str | None = None
                        for _, res in null_source_results:
                            if obs_text is None:
                                obs_text = _extract_obs_result_text(res.content)
                            for ref in res.subagent_trajectory_ref or ():
                                raw_sub_refs.append(_dump_v1_subagent_ref(ref))
                                res_tid, _ = _resolve_subagent_ref(
                                    ref,
                                    child_reason="compaction",
                                    child_parent_action_id=None,
                                    child_step_id=step_id,
                                )
                                if comp_trajectory_id is None:
                                    comp_trajectory_id = res_tid or (ref.trajectory_id or None)
                        if summary is None:
                            summary = obs_text
                        if raw_sub_refs:
                            comp_v1_ext["subagent_trajectory_ref"] = raw_sub_refs
                        if (
                            len(null_source_results) != 1
                            or null_source_results[0][1].content is not None
                            or null_source_results[0][1].extra is not None
                        ):
                            comp_v1_ext["compaction_observation"] = [
                                {
                                    "result_index": res_idx,
                                    "result": res.model_dump(exclude_none=True, mode="json"),
                                }
                                for res_idx, res in null_source_results
                            ]

                    if summary is None and v1_step.observation is not None:
                        for _, res in null_source_results:
                            obs_text = _extract_obs_result_text(res.content)
                            if obs_text is not None:
                                summary = obs_text
                                break
                        if summary is None:
                            for res in v1_step.observation.results:
                                obs_text = _extract_obs_result_text(res.content)
                                if obs_text is not None:
                                    summary = obs_text
                                    break

                    if summary is None:
                        summary = _extract_step_message_text(v1_step.message)

                    compaction = CompactionInfo(
                        trigger=trigger,
                        boundary=boundary,
                        step_id_start=comp_step_start,
                        step_id_end=comp_step_end,
                        summary=summary,
                        tokens_before=tokens_before,
                        tokens_after=tokens_after,
                        compaction_trajectory_id=comp_trajectory_id,
                        extensions=_with_v1_ext(comp_v1_ext),
                    )

                if not fold_null_obs_into_compaction:
                    for obs_idx, (res_idx, res) in enumerate(null_source_results):
                        syn_id = _allocate_synthetic_obs_id(step_id, obs_idx, used_action_ids)
                        syn_v1_ext: dict[str, Any] = {"synthetic_observation": True}
                        syn_output: list[ContentPart] = []
                        _append_obs_content(syn_output, res.content)
                        if isinstance(res.content, str):
                            syn_v1_ext["observation_content_was_string"] = True
                        elif isinstance(res.content, list):
                            if len(res.content) == 0:
                                syn_v1_ext["observation_content_was_empty_list"] = True
                            elif all(p.type == "text" for p in res.content):
                                syn_v1_ext["observation_content_was_string"] = False
                        syn_refs = list(res.subagent_trajectory_ref or ())
                        if syn_refs:
                            syn_v1_ext["subagent_trajectory_ref"] = [
                                _dump_v1_subagent_ref(r) for r in syn_refs
                            ]
                        if res.extra is not None:
                            syn_v1_ext["observation_extra"] = _deep_copy_value(res.extra)
                        syn_canonical = _build_canonical_from_refs(
                            syn_refs,
                            owner_action_id=syn_id,
                            owner_step_id=step_id,
                        )
                        syn_kwargs: dict[str, Any] = {
                            "action_id": syn_id,
                            "type": "internal",
                            "name": "observation",
                            "canonical": syn_canonical,
                            "extensions": _with_v1_ext(syn_v1_ext),
                        }
                        if syn_output:
                            syn_kwargs["output"] = syn_output
                        syn_act = Action(**syn_kwargs)
                        actions.append(syn_act)
                        action_result_indices.append((syn_act, [res_idx]))

                # Record explicit result_index on 1:1 / synthetic actions only when observation
                # result ordering differs from action ordering (keeps common goldens compact).
                natural_order = [idx for _, idxs in action_result_indices for idx in idxs]
                expected_order = list(range(len(natural_order)))
                if natural_order != expected_order:
                    for act, idxs in action_result_indices:
                        if len(idxs) == 1:
                            if act.extensions is None:
                                act.extensions = {}
                            ext_dict = act.extensions.setdefault(V1_EXTENSION_NAMESPACE, {})
                            ext_dict["observation_result_index"] = idxs[0]

                step_metrics = (
                    _upgrade_step_metrics(
                        v1_step.metrics,
                        trajectory_id=tid,
                        step_id=step_id,
                        on_finding=self.on_finding,
                    )
                    if v1_step.metrics is not None
                    else None
                )

                step_kwargs: dict[str, Any] = {
                    "step_id": step_id,
                    "original_trajectory_id": orig_traj_id,
                    "original_trajectory_reason": orig_traj_reason,
                    "source": v1_step.source,
                    "start_time": start_time,
                    "end_time": end_time,
                    "model": step_model,
                    "compaction": compaction,
                    "metrics": step_metrics,
                    "extensions": _with_v1_ext(step_v1_ext),
                }
                if content_parts:
                    step_kwargs["content"] = content_parts
                if actions:
                    step_kwargs["actions"] = actions
                v2_steps.append(Step(**step_kwargs))

            # Any embedded subagents not referenced by a SubagentTrajectoryRef are still flattened.
            if seg.subagent_trajectories:
                for emb_idx, emb_sub in enumerate(seg.subagent_trajectories):
                    if emb_idx in consumed_embedded:
                        continue
                    child_tid, was_renamed = self.allocate_child_trajectory_id(
                        emb_sub.trajectory_id,
                        parent_id=tid,
                        sub_index=next_sub_index,
                    )
                    next_sub_index += 1
                    child_sid = emb_sub.session_id if emb_sub.session_id else session_id
                    child_omitted_sid = emb_sub.session_id is None
                    spawned_children.append(
                        (
                            emb_sub,
                            {
                                "tid": child_tid,
                                "session_id": child_sid,
                                "omitted_session_id": child_omitted_sid,
                                "omitted_trajectory_id": emb_sub.trajectory_id is None,
                                "original_trajectory_id": (
                                    emb_sub.trajectory_id if was_renamed else None
                                ),
                                "parent_trajectory_id": tid,
                                "parent_reason": "subagent",
                                "parent_action_id": None,
                                "parent_step_id": None,
                                "embedded_subagent": True,
                                "embedded_subagent_index": emb_idx,
                                "embedded_segment_index": seg_idx if is_chain else None,
                                "external_trajectory_path": None,
                                "active_ext_refs": chain_ext_refs,
                                "active_obj_ids": chain_obj_ids,
                            },
                        )
                    )

            if is_chain:
                seg_desc: dict[str, Any] = {
                    "schema_version": seg.schema_version,
                    "step_id_start": seg_first_v2_step_id,
                    "step_id_end": seg_last_v2_step_id,
                }
                if seg.session_id is not None:
                    seg_desc["session_id"] = seg.session_id
                if seg.trajectory_id is not None:
                    seg_desc["trajectory_id"] = seg.trajectory_id
                if seg.continued_trajectory_ref is not None:
                    seg_desc["continued_trajectory_ref"] = seg.continued_trajectory_ref
                if dropped_copied:
                    seg_desc["dropped_copied_steps"] = dropped_copied
                if seg_idx > 0:
                    seg_desc["agent"] = seg.agent.model_dump(exclude_none=True, mode="json")
                    if seg.notes is not None:
                        seg_desc["notes"] = seg.notes
                    if seg.extra is not None:
                        seg_desc["extra"] = _deep_copy_value(seg.extra)
                if seg.final_metrics is not None:
                    seg_desc["final_metrics"] = seg.final_metrics.model_dump(
                        exclude_none=True, mode="json"
                    )
                segment_descriptors.append(seg_desc)

        traj_v1_ext: dict[str, Any] = {"schema_version": head.schema_version}
        if omitted_session_id:
            traj_v1_ext["omitted_session_id"] = True
        if omitted_trajectory_id:
            traj_v1_ext["omitted_trajectory_id"] = True
        if original_trajectory_id is not None:
            traj_v1_ext["original_trajectory_id"] = original_trajectory_id
        if embedded_subagent:
            traj_v1_ext["embedded_subagent"] = True
            if embedded_subagent_index is not None:
                traj_v1_ext["embedded_subagent_index"] = embedded_subagent_index
            if embedded_segment_index is not None:
                traj_v1_ext["embedded_segment_index"] = embedded_segment_index
        if external_trajectory_path is not None:
            traj_v1_ext["external_trajectory_path"] = external_trajectory_path
        if not is_chain and unresolved_tail_ref is not None:
            traj_v1_ext["continued_trajectory_ref"] = unresolved_tail_ref
        if head.extra is not None:
            traj_v1_ext["extra"] = _deep_copy_value(head.extra)
        if is_chain:
            traj_v1_ext["continuation_segments"] = segment_descriptors

        final_metrics: FinalMetrics | None = None
        if not is_chain:
            if head.final_metrics is not None:
                final_metrics = _upgrade_final_metrics(
                    head.final_metrics,
                    trajectory_id=tid,
                    on_finding=self.on_finding,
                )
            else:
                traj_v1_ext["omitted_final_metrics"] = True

        traj_kwargs: dict[str, Any] = {
            "parent_trajectory_id": parent_trajectory_id,
            "parent_reason": parent_reason,
            "parent_action_id": parent_action_id,
            "parent_step_id": parent_step_id,
            "agent": agent_meta,
            "final_metrics": final_metrics,
            "notes": head.notes,
            "extensions": _with_v1_ext(traj_v1_ext),
        }
        if environments:
            traj_kwargs["environments"] = environments

        bundle = TrajectoryWithSteps(
            session_id=session_id,
            trajectory_id=tid,
            trajectory=Trajectory(**traj_kwargs),
            steps=v2_steps,
        )
        self.trajectories.append(bundle)

        for child_v1, child_kwargs in spawned_children:
            self.upgrade_trajectory(child_v1, depth=depth + 1, **child_kwargs)

        return bundle


def upgrade_v1(
    trajectory: V1Trajectory,
    *,
    trajectory_id: str | None = None,
    parent_trajectory_id: str | None = None,
    resolver: TrajectoryResolver | None = None,
    media_root: Path | None = None,
    normalizer: ActionNormalizer | None = None,
    on_finding: FindingCallback | None = None,
) -> AtifTrajectoriesDocument:
    """Upgrade an ATIF v1.0–v1.8 :class:`~atif.v1.Trajectory` to an ATIF v2.0 document.

    Preserves all v1 ``extra`` dicts verbatim by copying them into
    ``extensions["com.harborframework.v1"].extra``, follows forward
    ``continued_trajectory_ref`` chains and external ``subagent_trajectory_ref.trajectory_path``
    pointers via ``resolver`` with cycle guards, optionally computes sandboxed SHA-256 digests
    under ``media_root``, optionally enriches actions with ``normalizer``, and hydrates the
    returned :class:`~atif.v2.documents.AtifTrajectoriesDocument` (``recompute=False``).

    Never mutates ``trajectory``.
    """
    from atif.v1.trajectory import Trajectory as V1TrajectoryCls

    if not isinstance(trajectory, V1TrajectoryCls):
        raise TypeError(f"Expected atif.v1.Trajectory, got {type(trajectory).__name__}")
    if normalizer is not None and not isinstance(normalizer, ActionNormalizer):
        raise TypeError(f"Expected ActionNormalizer or None, got {type(normalizer).__name__}")

    if trajectory_id is not None:
        if not isinstance(trajectory_id, str) or not trajectory_id:
            raise MigrationError("trajectory_id override must be a non-empty string.")
        root_tid = trajectory_id
        omitted_tid = trajectory.trajectory_id is None
        orig_tid = (
            trajectory.trajectory_id
            if (trajectory.trajectory_id is not None and trajectory.trajectory_id != root_tid)
            else None
        )
    elif isinstance(trajectory.trajectory_id, str) and trajectory.trajectory_id:
        root_tid = trajectory.trajectory_id
        omitted_tid = False
        orig_tid = None
    elif isinstance(trajectory.session_id, str) and trajectory.session_id:
        root_tid = trajectory.session_id
        omitted_tid = True
        orig_tid = None
    else:
        raise MigrationError(
            "Root ATIF v1.x Trajectory omits both trajectory_id and session_id (or both are "
            "empty); pass an explicit non-empty trajectory_id."
        )

    if parent_trajectory_id is not None and (
        not isinstance(parent_trajectory_id, str) or not parent_trajectory_id
    ):
        raise MigrationError("parent_trajectory_id must be a non-empty string when supplied.")

    root_sid = (
        trajectory.session_id
        if isinstance(trajectory.session_id, str) and trajectory.session_id
        else None
    )

    ctx = _UpgradeContext(
        resolver=resolver,
        media_root=Path(media_root) if media_root is not None else None,
        on_finding=on_finding,
    )
    ctx.used_trajectory_ids.add(root_tid)
    ctx.upgrade_trajectory(
        trajectory,
        tid=root_tid,
        session_id=root_sid,
        omitted_session_id=False,
        omitted_trajectory_id=omitted_tid,
        original_trajectory_id=orig_tid,
        parent_trajectory_id=parent_trajectory_id,
        parent_reason="continuation" if parent_trajectory_id is not None else None,
        parent_action_id=None,
        parent_step_id=None,
        embedded_subagent=False,
        embedded_subagent_index=None,
        embedded_segment_index=None,
        external_trajectory_path=None,
        active_ext_refs=frozenset(),
        active_obj_ids=frozenset(),
    )

    sessions = [SessionRecord(session_id=sid, session=Session()) for sid in ctx.session_order]
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        sessions=sessions,
        trajectories=ctx.trajectories,
    )
    if normalizer is not None:
        doc = normalize_document_actions(doc, normalizer, overwrite=False)
    return hydrate(doc, recompute=False)


# ---------------------------------------------------------------------------
# ATIF v2.0 -> ATIF v1.x downgrade
# ---------------------------------------------------------------------------


def _emit_lossy(
    on_finding: FindingCallback | None,
    message: str,
    *,
    trajectory_id: str | None = None,
    step_id: int | None = None,
    action_id: str | None = None,
    field_path: str | None = None,
) -> None:
    _emit(
        on_finding,
        Finding(
            rule_id="migration-lossy-downgrade",
            severity=Severity.WARNING,
            message=message,
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=field_path,
        ),
    )


def _downgrade_content_part(
    part: ContentPart,
    *,
    has_v1_origin: bool,
    trajectory_id: str,
    step_id: int,
    action_id: str | None,
    field_path: str,
    on_finding: FindingCallback | None,
) -> Any | None:
    from atif.v1.content import AudioSource as V1AudioSource
    from atif.v1.content import ContentPart as V1ContentPart
    from atif.v1.content import ImageSource as V1ImageSource

    if part.modified_fields is not None or _has_non_v1_extensions(part.extensions):
        _emit_lossy(
            on_finding,
            "Dropped v2-only modified_fields or non-v1 extensions on ContentPart.",
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=field_path,
        )

    if part.type == "text":
        return V1ContentPart(type="text", text=part.text if part.text is not None else "")

    if part.type == "image" and part.source is not None:
        src = part.source
        if src.media_type not in _VALID_V1_IMAGE_MEDIA_TYPES:
            _emit_lossy(
                on_finding,
                f"Dropped image ContentPart with unsupported v1 media_type {src.media_type!r}.",
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=field_path,
            )
            return None
        path_val = src.uri
        if path_val is None:
            if src.digest is not None:
                path_val = src.digest
                _emit_lossy(
                    on_finding,
                    "Substituted digest for missing MediaSource.uri on image ContentPart.",
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=field_path,
                )
            else:
                _emit_lossy(
                    on_finding,
                    "Dropped image ContentPart missing both uri and digest.",
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=field_path,
                )
                return None
        if not has_v1_origin and (
            src.digest is not None or src.size_bytes is not None or src.filename is not None
        ):
            _emit_lossy(
                on_finding,
                "Dropped v2 MediaSource metadata (digest/size_bytes/filename) on image part.",
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=field_path,
            )
        return V1ContentPart(
            type="image",
            source=V1ImageSource(media_type=cast(Any, src.media_type), path=path_val),
        )

    if part.type == "audio" and part.source is not None:
        src = part.source
        norm_audio = _AUDIO_MEDIA_TYPE_ALIASES.get(
            src.media_type.strip().lower(), src.media_type.strip().lower()
        )
        if norm_audio not in _VALID_V1_AUDIO_MEDIA_TYPES:
            _emit_lossy(
                on_finding,
                f"Dropped audio ContentPart with unsupported v1 media_type {src.media_type!r}.",
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=field_path,
            )
            return None
        path_val = src.uri
        if path_val is None:
            if src.digest is not None:
                path_val = src.digest
                _emit_lossy(
                    on_finding,
                    "Substituted digest for missing MediaSource.uri on audio ContentPart.",
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=field_path,
                )
            else:
                _emit_lossy(
                    on_finding,
                    "Dropped audio ContentPart missing both uri and digest.",
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=field_path,
                )
                return None
        dur = src.duration_sec
        if dur is not None and not _is_nonneg_finite_number(dur):
            _emit_lossy(
                on_finding,
                f"Dropped invalid audio duration_sec {dur!r} during v1 downgrade.",
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=field_path,
            )
            dur = None
        if not has_v1_origin and (
            src.digest is not None or src.size_bytes is not None or src.filename is not None
        ):
            _emit_lossy(
                on_finding,
                "Dropped v2 MediaSource metadata (digest/size_bytes/filename) on audio part.",
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=field_path,
            )
        return V1ContentPart(
            type="audio",
            source=V1AudioSource(
                media_type=cast(Any, norm_audio),
                path=path_val,
                duration_sec=dur,
            ),
        )

    _emit_lossy(
        on_finding,
        f"Dropped v2 ContentPart of unsupported v1 type {part.type!r}.",
        trajectory_id=trajectory_id,
        step_id=step_id,
        action_id=action_id,
        field_path=field_path,
    )
    return None


_OPAQUE_EXTRA_SKIP_FIELDS: frozenset[str] = frozenset(
    {
        "annotations",
        "arguments",
        "data",
        "extensions",
        "headers",
        "input_schema",
        "manifest",
        "output_schema",
        "parameters",
        "requested_schema",
    }
)


def _warn_wire_model_extras(
    root: WireModel,
    *,
    base_path: str,
    trajectory_id: str | None = None,
    step_id: int | None = None,
    action_id: str | None = None,
    on_finding: FindingCallback | None,
) -> None:
    """Iteratively emit ``migration-lossy-downgrade`` for any ``ATIF-v2.x`` ``model_extra``."""
    if on_finding is None:
        return
    stack: list[tuple[WireModel, str, int | None, str | None]] = [
        (root, base_path, step_id, action_id)
    ]
    visited: set[int] = set()
    while stack:
        current, cur_path, cur_step_id, cur_action_id = stack.pop()
        cur_id = id(current)
        if cur_id in visited:
            continue
        visited.add(cur_id)
        if current.model_extra:
            keys = ", ".join(repr(k) for k in sorted(current.model_extra))
            _emit_lossy(
                on_finding,
                f"Dropped ATIF-v2.x unknown field(s) ({keys}) at {cur_path}.",
                trajectory_id=trajectory_id,
                step_id=cur_step_id,
                action_id=cur_action_id,
                field_path=cur_path,
            )
        for fname in reversed(tuple(type(current).model_fields)):
            if fname in _OPAQUE_EXTRA_SKIP_FIELDS:
                continue
            val = getattr(current, fname)
            if val is None:
                continue
            next_path = f"{cur_path}.{fname}"
            if isinstance(val, WireModel):
                stack.append((val, next_path, cur_step_id, cur_action_id))
            elif type(val) is list:
                for idx in range(len(val) - 1, -1, -1):
                    item = val[idx]
                    if isinstance(item, WireModel):
                        item_action_id = (
                            item.action_id if isinstance(item, Action) else cur_action_id
                        )
                        stack.append((item, f"{next_path}[{idx}]", cur_step_id, item_action_id))
            elif type(val) is dict:
                for dk, dv in reversed(list(val.items())):
                    if isinstance(dv, WireModel):
                        stack.append((dv, f"{next_path}.{dk}", cur_step_id, cur_action_id))


def _collect_v1_subagent_ids(subagents: list[V1Trajectory] | None) -> frozenset[str]:
    """Iteratively collect all embedded ``trajectory_id`` values inside ``subagents``."""
    if not subagents:
        return frozenset()
    found: set[str] = set()
    stack: list[tuple[V1Trajectory, int]] = [(sub, 1) for sub in subagents]
    while stack:
        cur, cur_depth = stack.pop()
        if cur_depth > MAX_SUBAGENT_DEPTH:
            continue
        if isinstance(cur.trajectory_id, str) and cur.trajectory_id:
            found.add(cur.trajectory_id)
        if cur.subagent_trajectories:
            for child in cur.subagent_trajectories:
                stack.append((child, cur_depth + 1))
    return frozenset(found)


def _compute_min_v1_minor(traj: V1Trajectory) -> int:
    """Return the minimum ATIF v1.x minor version required by features emitted in ``traj``.

    Aligns with the archival v1.x version gates enforced by :mod:`atif.validation` and
    ``validateV1Document()`` (without bumping solely for optional fields accepted on older
    recorded ``schema_version`` values such as ``trajectory_id``, ``llm_call_count``,
    ``ToolCall.extra``, or ``ObservationResult.extra``):

    - ``audio`` :class:`~atif.v1.ContentPart` requires ``>= ATIF-v1.8``.
    - Omitted ``session_id``, embedded ``subagent_trajectories``, or embedded
      ``subagent_trajectory_ref.trajectory_id`` requires ``>= ATIF-v1.7``.
    - Multimodal :class:`~atif.v1.ContentPart` list requires ``>= ATIF-v1.6``.
    - ``agent.tool_definitions`` requires ``>= ATIF-v1.5``.
    """
    min_minor = 0
    if not traj.session_id:
        min_minor = max(min_minor, 7)
    if traj.subagent_trajectories:
        min_minor = max(min_minor, 7)
    if traj.agent.tool_definitions is not None:
        min_minor = max(min_minor, 5)

    for step in traj.steps:
        if isinstance(step.message, list):
            min_minor = max(min_minor, 6)
            if any(part.type == "audio" for part in step.message):
                min_minor = max(min_minor, 8)
        if step.observation is not None:
            for res in step.observation.results:
                if isinstance(res.content, list):
                    min_minor = max(min_minor, 6)
                    if any(part.type == "audio" for part in res.content):
                        min_minor = max(min_minor, 8)
                if res.subagent_trajectory_ref and any(
                    ref.trajectory_id is not None for ref in res.subagent_trajectory_ref
                ):
                    min_minor = max(min_minor, 7)
    return min_minor


def _bump_v1_schema_version(
    traj: V1Trajectory,
    *,
    trajectory_id: str,
    on_finding: FindingCallback | None,
) -> V1Trajectory:
    """Ensure ``traj.schema_version`` and version-gated refs are valid for the target v1.x."""
    min_minor = _compute_min_v1_minor(traj)
    cur_minor = int(traj.schema_version.split(".")[1])
    target_minor = max(cur_minor, min_minor)
    final_sv: V1SchemaVersion = traj.schema_version
    if cur_minor < min_minor:
        final_sv = cast(V1SchemaVersion, f"ATIF-v1.{min_minor}")
        _emit_lossy(
            on_finding,
            f"Bumped schema_version from {traj.schema_version!r} to {final_sv!r} "
            f"to satisfy ATIF-v1.{min_minor} feature version gates.",
            trajectory_id=trajectory_id,
            field_path="schema_version",
        )

    updated_steps: list[Any] | None = None
    if target_minor >= 7:
        for s_idx, step in enumerate(traj.steps):
            if step.observation is None:
                continue
            updated_results: list[Any] | None = None
            for r_idx, res in enumerate(step.observation.results):
                if not res.subagent_trajectory_ref:
                    continue
                kept_refs = []
                dropped_any = False
                for ref in res.subagent_trajectory_ref:
                    if ref.trajectory_id is None and ref.trajectory_path is None:
                        dropped_any = True
                        _emit_lossy(
                            on_finding,
                            f"Dropped unrepresentable session_id-only SubagentTrajectoryRef "
                            f"(session_id={ref.session_id!r}) because target schema_version "
                            f"{final_sv!r} requires trajectory_id or trajectory_path.",
                            trajectory_id=trajectory_id,
                            step_id=step.step_id,
                            field_path="observation.results.subagent_trajectory_ref",
                        )
                    else:
                        kept_refs.append(ref)
                if dropped_any:
                    if updated_results is None:
                        updated_results = list(step.observation.results)
                    updated_results[r_idx] = res.model_copy(
                        update={"subagent_trajectory_ref": kept_refs or None}
                    )
            if updated_results is not None:
                if updated_steps is None:
                    updated_steps = list(traj.steps)
                updated_steps[s_idx] = step.model_copy(
                    update={
                        "observation": step.observation.model_copy(
                            update={"results": updated_results}
                        )
                    }
                )

    updates: dict[str, Any] = {}
    if final_sv != traj.schema_version:
        updates["schema_version"] = final_sv
    if updated_steps is not None:
        updates["steps"] = updated_steps
    if updates:
        return traj.model_copy(update=updates)
    return traj


@contextmanager
def _v1_schema_version_scope(version: str) -> Generator[None]:
    """Propagate target v1 ``schema_version`` to nested Pydantic validators during downgrade."""
    from atif.v1.subagent_trajectory_ref import _ACTIVE_V1_SCHEMA_VERSION

    token = _ACTIVE_V1_SCHEMA_VERSION.set(version)
    try:
        yield
    finally:
        _ACTIVE_V1_SCHEMA_VERSION.reset(token)


def _downgrade_subagent_refs(
    raw_refs: list[dict[str, Any]] | None,
    canonical: CanonicalAction | None,
    *,
    trajectory_id: str,
    step_id: int,
    action_id: str | None,
    on_finding: FindingCallback | None,
    known_embedded_ids: frozenset[str] | None = None,
    v1_schema_version: str = "ATIF-v1.8",
) -> tuple[list[Any] | None, bool]:
    """Restore ``SubagentTrajectoryRef`` entries and report whether ``canonical`` was lossless."""
    from atif.v1.subagent_trajectory_ref import SubagentTrajectoryRef as V1SubagentTrajectoryRef

    v1_ctx = {"atif_v1_schema_version": v1_schema_version}
    if raw_refs is not None:
        restored: list[Any] = []
        for item in raw_refs:
            if not isinstance(item, dict):
                continue
            try:
                restored.append(
                    V1SubagentTrajectoryRef.model_validate(_deep_copy_value(item), context=v1_ctx)
                )
            except ValidationError:
                _emit_lossy(
                    on_finding,
                    "Skipped invalid com.harborframework.v1.subagent_trajectory_ref entry.",
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path="canonical",
                )
        canonical_is_pure_v1_subagent = False
        if canonical is not None and (
            (canonical.type == "subagent" and canonical.subagent is not None)
            or (
                canonical.type == "multi"
                and canonical.multi is not None
                and canonical.multi.actions is not None
                and all(a.type == "subagent" for a in canonical.multi.actions)
            )
        ):
            canonical_is_pure_v1_subagent = (
                canonical.reason is None and canonical.mcp is None and not canonical.extensions
            )
        return (restored or None), canonical_is_pure_v1_subagent

    # Native v2 canonical subagent / multi-subagent overlay without v1 extension backup.
    if canonical is None:
        return None, True
    sub_items: list[CanonicalSubagent] = []
    if canonical.type == "subagent" and canonical.subagent is not None:
        sub_items = [canonical.subagent]
    elif (
        canonical.type == "multi"
        and canonical.multi is not None
        and canonical.multi.actions
        and all(a.type == "subagent" and a.subagent is not None for a in canonical.multi.actions)
    ):
        sub_items = [a.subagent for a in canonical.multi.actions if a.subagent is not None]

    if not sub_items:
        return None, False

    converted: list[Any] = []
    for sub in sub_items:
        if sub.trajectory_id is None and sub.uri is None:
            continue
        if sub.uri is None and (
            not sub.trajectory_id
            or (known_embedded_ids is not None and sub.trajectory_id not in known_embedded_ids)
        ):
            _emit_lossy(
                on_finding,
                f"Dropped dangling native CanonicalSubagent reference "
                f"(trajectory_id={sub.trajectory_id!r}) with no embedded child trajectory "
                "or trajectory_path.",
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path="canonical.subagent",
            )
            continue
        extra = {"agent_name": sub.agent_name} if sub.agent_name is not None else None
        converted.append(
            V1SubagentTrajectoryRef(
                trajectory_id=sub.trajectory_id,
                trajectory_path=sub.uri,
                extra=extra,
            )
        )
    return (converted or None), False


def _downgrade_agent(
    v2_agent: AgentMetadata,
    *,
    environments: list[EnvironmentDefinition],
    trajectory_id: str,
    on_finding: FindingCallback | None,
) -> Any:
    from atif.v1.agent import Agent as V1Agent

    agent_v1 = _get_v1_dict(v2_agent.extensions)
    orig_extra = (
        _deep_copy_value(agent_v1["extra"]) if isinstance(agent_v1.get("extra"), dict) else None
    )

    if isinstance(agent_v1.get("original_agent_name"), str):
        name = agent_v1["original_agent_name"]
    elif v2_agent.name:
        name = v2_agent.name
    else:
        name = "unknown"
        _emit_lossy(
            on_finding,
            "v2 AgentMetadata.name was empty; substituted 'unknown' for required v1 Agent.name.",
            trajectory_id=trajectory_id,
            field_path="agent.name",
        )
    if v2_agent.version is not None and (v2_agent.version or bool(agent_v1)):
        version = v2_agent.version
    else:
        version = "unknown"
        _emit_lossy(
            on_finding,
            "v2 AgentMetadata.version was absent or empty; substituted 'unknown' "
            "for required v1 Agent.version.",
            trajectory_id=trajectory_id,
            field_path="agent.version",
        )

    model_name = v2_agent.model.name if v2_agent.model is not None else None
    if v2_agent.model is not None and any(
        getattr(v2_agent.model, f) not in (None, [])
        for f in (
            "provider",
            "version",
            "reasoning_effort",
            "reasoning_budget",
            "context_window_tokens",
            "supported_modalities",
            "parameters",
            "identifier",
            "extensions",
        )
    ):
        _emit_lossy(
            on_finding,
            "Dropped v2-only fields on agent.model (v1 Agent only stores model_name).",
            trajectory_id=trajectory_id,
            field_path="agent.model",
        )

    promoted_instr = orig_extra is not None and (
        orig_extra.get("system_instructions") == v2_agent.system_instructions
        or orig_extra.get("instructions") == v2_agent.system_instructions
    )
    if v2_agent.system_instructions is not None and not promoted_instr:
        _emit_lossy(
            on_finding,
            "Dropped v2 agent.system_instructions (not present in com.harborframework.v1.extra).",
            trajectory_id=trajectory_id,
            field_path="agent.system_instructions",
        )

    if any(
        getattr(v2_agent, f) not in (None, [])
        for f in ("role", "identifier", "skills", "mcp_servers", "subagents", "modified_fields")
    ) or _has_non_v1_extensions(v2_agent.extensions):
        _emit_lossy(
            on_finding,
            "Dropped v2-only AgentMetadata fields "
            "(role/identifier/skills/mcp_servers/subagents/extensions).",
            trajectory_id=trajectory_id,
            field_path="agent",
        )

    if environments:
        env_from_v1 = (
            len(environments) == 1
            and orig_extra is not None
            and (isinstance(orig_extra.get("cwd"), str) or isinstance(orig_extra.get("git"), dict))
            and all(
                getattr(environments[0], f) is None
                for f in (
                    "name",
                    "os",
                    "os_version",
                    "arch",
                    "shell",
                    "identifier",
                    "sandbox",
                    "extensions",
                )
            )
        )
        if not env_from_v1:
            _emit_lossy(
                on_finding,
                f"Dropped {len(environments)} v2 Trajectory.environments "
                "entry(ies) during v1 downgrade.",
                trajectory_id=trajectory_id,
                field_path="environments",
            )

    tool_definitions: list[dict[str, Any]] | None = None
    if v2_agent.tools:
        tool_definitions = []
        for idx, td in enumerate(v2_agent.tools):
            td_v1 = _get_v1_dict(td.extensions)
            raw_td = td_v1.get("raw_tool_definition")
            if isinstance(raw_td, dict):
                tool_definitions.append(_deep_copy_value(raw_td))
            else:
                fn_obj: dict[str, Any] = {"name": td.name}
                if td.description is not None:
                    fn_obj["description"] = td.description
                if td.input_schema is not None:
                    fn_obj["parameters"] = _deep_copy_value(td.input_schema)
                tool_definitions.append({"type": "function", "function": fn_obj})
                if any(
                    getattr(td, f) is not None
                    for f in (
                        "title",
                        "output_schema",
                        "annotations",
                        "executor",
                        "mcp_server",
                        "identifier",
                    )
                ) or _has_non_v1_extensions(td.extensions):
                    _emit_lossy(
                        on_finding,
                        f"Dropped v2-only fields on agent.tools[{idx}] ({td.name!r}).",
                        trajectory_id=trajectory_id,
                        field_path=f"agent.tools[{idx}]",
                    )
    elif agent_v1.get("empty_tool_definitions") is True:
        tool_definitions = []

    return V1Agent(
        name=name,
        version=version,
        model_name=model_name,
        tool_definitions=tool_definitions,
        extra=orig_extra,
    )


def _downgrade_step_metrics(
    m: StepMetrics,
    *,
    trajectory_id: str,
    step_id: int,
    on_finding: FindingCallback | None,
) -> Any:
    from atif.v1.metrics import Metrics as V1Metrics

    m_v1 = _get_v1_dict(m.extensions)
    orig_extra = _deep_copy_value(m_v1["extra"]) if isinstance(m_v1.get("extra"), dict) else None

    cw_in_extra = orig_extra is not None and any(k in orig_extra for k in _CACHE_WRITE_ALIASES)
    rt_in_extra = orig_extra is not None and any(k in orig_extra for k in _REASONING_TOKEN_ALIASES)
    cs_in_extra = orig_extra is not None and "cost_source" in orig_extra

    if (
        (m.cache_write_tokens is not None and not cw_in_extra)
        or (m.reasoning_tokens is not None and not rt_in_extra)
        or (m.cost_source is not None and not cs_in_extra)
        or any(
            getattr(m, f) not in (None, [])
            for f in (
                "retry_count",
                "time_to_first_token_ms",
                "duration_ms",
                "response_id",
                "granular",
            )
        )
        or _has_non_v1_extensions(m.extensions)
    ):
        _emit_lossy(
            on_finding,
            "Dropped v2-only StepMetrics fields "
            "(e.g. cache_write_tokens/reasoning_tokens/duration_ms/response_id/granular).",
            trajectory_id=trajectory_id,
            step_id=step_id,
            field_path="metrics",
        )

    prompt_ids = (
        list(m.prompt_token_ids)
        if (m.prompt_token_ids or "prompt_token_ids" in m.model_fields_set)
        else None
    )
    completion_ids = (
        list(m.completion_token_ids)
        if (m.completion_token_ids or "completion_token_ids" in m.model_fields_set)
        else None
    )
    logprobs = list(m.logprobs) if (m.logprobs or "logprobs" in m.model_fields_set) else None

    raw_unpromoted_cached = m_v1.get("unpromoted_cached_tokens")
    cached_tokens = (
        m.cache_read_tokens
        if m.cache_read_tokens is not None
        else (raw_unpromoted_cached if type(raw_unpromoted_cached) is int else None)
    )

    return V1Metrics(
        prompt_tokens=m.input_tokens,
        completion_tokens=m.output_tokens,
        cached_tokens=cached_tokens,
        cost_usd=m.cost_usd,
        prompt_token_ids=prompt_ids,
        completion_token_ids=completion_ids,
        logprobs=logprobs,
        extra=orig_extra,
    )


def _downgrade_final_metrics(
    fm: FinalMetrics,
    *,
    trajectory_id: str,
    on_finding: FindingCallback | None,
) -> Any:
    from atif.v1.final_metrics import FinalMetrics as V1FinalMetrics

    fm_v1 = _get_v1_dict(fm.extensions)
    orig_extra = _deep_copy_value(fm_v1["extra"]) if isinstance(fm_v1.get("extra"), dict) else None

    cw_in_extra = orig_extra is not None and any(
        k in orig_extra for k in _TOTAL_CACHE_WRITE_ALIASES
    )
    rt_in_extra = orig_extra is not None and any(
        k in orig_extra for k in _TOTAL_REASONING_TOKEN_ALIASES
    )
    dur_in_extra = orig_extra is not None and "total_duration_ms" in orig_extra
    cs_in_extra = orig_extra is not None and "cost_source" in orig_extra

    if (
        (fm.total_cache_write_tokens is not None and not cw_in_extra)
        or (fm.total_reasoning_tokens is not None and not rt_in_extra)
        or (fm.total_duration_ms is not None and not dur_in_extra)
        or (fm.cost_source is not None and not cs_in_extra)
        or fm.total_llm_calls is not None
        or bool(fm.granular)
        or _has_non_v1_extensions(fm.extensions)
    ):
        _emit_lossy(
            on_finding,
            "Dropped v2-only FinalMetrics fields "
            "(e.g. total_llm_calls/total_duration_ms/granular).",
            trajectory_id=trajectory_id,
            field_path="final_metrics",
        )

    raw_unpromoted_total_cached = fm_v1.get("unpromoted_total_cached_tokens")
    total_cached_tokens = (
        fm.total_cache_read_tokens
        if fm.total_cache_read_tokens is not None
        else (raw_unpromoted_total_cached if type(raw_unpromoted_total_cached) is int else None)
    )

    return V1FinalMetrics(
        total_prompt_tokens=fm.total_input_tokens,
        total_completion_tokens=fm.total_output_tokens,
        total_cached_tokens=total_cached_tokens,
        total_cost_usd=fm.total_cost_usd,
        total_steps=fm.total_steps if (fm.total_steps is None or fm.total_steps >= 0) else None,
        extra=orig_extra,
    )


def _downgrade_step(
    v2_step: Step,
    *,
    target_step_id: int,
    has_v1_origin: bool,
    trajectory_id: str,
    on_finding: FindingCallback | None,
    known_embedded_ids: frozenset[str] | None = None,
    force_copied_context: bool = False,
    v1_schema_version: str = "ATIF-v1.8",
) -> Any:
    with _v1_schema_version_scope(v1_schema_version):
        return _downgrade_step_in_scope(
            v2_step,
            target_step_id=target_step_id,
            has_v1_origin=has_v1_origin,
            trajectory_id=trajectory_id,
            on_finding=on_finding,
            known_embedded_ids=known_embedded_ids,
            force_copied_context=force_copied_context,
            v1_schema_version=v1_schema_version,
        )


def _downgrade_step_in_scope(
    v2_step: Step,
    *,
    target_step_id: int,
    has_v1_origin: bool,
    trajectory_id: str,
    on_finding: FindingCallback | None,
    known_embedded_ids: frozenset[str] | None = None,
    force_copied_context: bool = False,
    v1_schema_version: str = "ATIF-v1.8",
) -> Any:
    from atif.v1.observation import Observation as V1Observation
    from atif.v1.observation_result import ObservationResult as V1ObservationResult
    from atif.v1.step import Step as V1Step
    from atif.v1.tool_call import ToolCall as V1ToolCall

    _warn_wire_model_extras(
        v2_step,
        base_path="step",
        trajectory_id=trajectory_id,
        step_id=target_step_id,
        on_finding=on_finding,
    )

    step_v1 = _get_v1_dict(v2_step.extensions)
    step_extra = (
        _deep_copy_value(step_v1["extra"]) if isinstance(step_v1.get("extra"), dict) else None
    )

    if v2_step.source in _VALID_V1_SOURCES:
        source = cast(Literal["system", "user", "agent"], v2_step.source)
    else:
        source = "system"
        _emit_lossy(
            on_finding,
            f"Mapped unrecognized v2 step.source {v2_step.source!r} to 'system'.",
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            field_path="source",
        )

    # Always derive v1 Step.timestamp in UTC RFC 3339 Z from the current v2 Step.start_time;
    # ``com.harborframework.v1.original_timestamp`` is preserved strictly for archival inspection.
    timestamp: str | None = None
    if v2_step.start_time is not None:
        timestamp = _ensure_v1_valid_timestamp(
            _safe_v2_timestamp_to_utc_z(v2_step.start_time),
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            on_finding=on_finding,
        )

    # Check v2-only step fields.
    if any(
        getattr(v2_step, f) not in (None, [])
        for f in ("agent_name", "citations", "error", "stop_reason", "modified_fields")
    ) or _has_non_v1_extensions(v2_step.extensions):
        _emit_lossy(
            on_finding,
            "Dropped v2-only Step fields "
            "(agent_name/citations/error/stop_reason/modified_fields/extensions).",
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            field_path="step",
        )

    # Partition step.content into reasoning vs message parts (skipping action markers).
    reasoning_chunks: list[str] = []
    v1_msg_parts: list[Any] = []
    for idx, part in enumerate(v2_step.content):
        if part.type == "action":
            continue
        if part.type == "reasoning" and part.reasoning is not None:
            if part.reasoning.summarized is not None or part.reasoning.signature is not None:
                _emit_lossy(
                    on_finding,
                    "Dropped v2 ReasoningContent.summarized/signature during v1 downgrade.",
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    field_path=f"content[{idx}].reasoning",
                )
            if part.reasoning.text is not None:
                reasoning_chunks.append(part.reasoning.text)
            continue
        converted_part = _downgrade_content_part(
            part,
            has_v1_origin=has_v1_origin,
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            action_id=None,
            field_path=f"content[{idx}]",
            on_finding=on_finding,
        )
        if converted_part is not None:
            v1_msg_parts.append(converted_part)

    if len(reasoning_chunks) > 1:
        _emit_lossy(
            on_finding,
            "Concatenated multiple reasoning ContentParts into a single "
            "v1 reasoning_content string.",
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            field_path="content",
        )
    reasoning_content: str | None = "".join(reasoning_chunks) if reasoning_chunks else None

    msg_was_string = step_v1.get("message_was_string")
    message: str | list[Any]
    if msg_was_string is True:
        if all(p.type == "text" for p in v1_msg_parts):
            message = "".join(p.text or "" for p in v1_msg_parts)
        else:
            message = v1_msg_parts
    elif msg_was_string is False:
        message = v1_msg_parts
    elif not v1_msg_parts:
        message = ""
    elif all(p.type == "text" for p in v1_msg_parts):
        message = "".join(p.text or "" for p in v1_msg_parts)
    else:
        message = v1_msg_parts

    # Model metadata (agent-only in v1).
    model_name: str | None = None
    reasoning_effort: str | float | None = None
    if v2_step.model is not None:
        if source != "agent":
            _emit_lossy(
                on_finding,
                f"Stripped step.model on non-agent step (source={source!r}); "
                "v1 forbids model_name/reasoning_effort on non-agent steps.",
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                field_path="model",
            )
        else:
            model_name = v2_step.model.name
            if (
                v2_step.model.reasoning_effort is not None
                and v2_step.model.reasoning_budget is not None
            ):
                reasoning_effort = v2_step.model.reasoning_effort
                if step_extra is None:
                    step_extra = {}
                step_extra.setdefault("reasoning_budget", v2_step.model.reasoning_budget)
                _emit_lossy(
                    on_finding,
                    "Step.model carried both reasoning_effort and reasoning_budget; "
                    "kept reasoning_effort and stashed reasoning_budget in step.extra.",
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    field_path="model",
                )
            elif v2_step.model.reasoning_effort is not None:
                reasoning_effort = v2_step.model.reasoning_effort
            elif v2_step.model.reasoning_budget is not None:
                reasoning_effort = v2_step.model.reasoning_budget
            if any(
                getattr(v2_step.model, f) not in (None, [])
                for f in (
                    "provider",
                    "version",
                    "context_window_tokens",
                    "supported_modalities",
                    "parameters",
                    "identifier",
                    "extensions",
                )
            ):
                _emit_lossy(
                    on_finding,
                    "Dropped v2-only Step.model fields during v1 downgrade.",
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    field_path="model",
                )
    elif "raw_reasoning_effort" in step_v1 and source == "agent":
        raw_re = step_v1["raw_reasoning_effort"]
        if isinstance(raw_re, (str, int, float)) and type(raw_re) is not bool:
            reasoning_effort = raw_re

    if reasoning_content is not None and source != "agent":
        _emit_lossy(
            on_finding,
            f"Stripped reasoning_content on non-agent step (source={source!r}); "
            "v1 forbids reasoning_content on non-agent steps.",
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            field_path="content",
        )
        reasoning_content = None

    # Actions -> tool_calls + observation results.
    tool_calls: list[Any] = []
    indexed_obs_results: list[tuple[int, int, Any]] = []
    fallback_order = 0

    def _convert_output_slice(
        parts: list[ContentPart],
        *,
        content_kind: str | None,
        empty_list_flag: bool,
        action_id: str,
    ) -> str | list[Any] | None:
        if content_kind == "none":
            return None
        v1_out_parts: list[Any] = []
        for pidx, cp in enumerate(parts):
            conv = _downgrade_content_part(
                cp,
                has_v1_origin=has_v1_origin,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=action_id,
                field_path=f"actions.{action_id}.output[{pidx}]",
                on_finding=on_finding,
            )
            if conv is not None:
                v1_out_parts.append(conv)
        if content_kind == "string":
            if all(p.type == "text" for p in v1_out_parts):
                return "".join(p.text or "" for p in v1_out_parts)
            return v1_out_parts
        if content_kind == "parts":
            return v1_out_parts
        if empty_list_flag and not v1_out_parts:
            return []
        if not v1_out_parts:
            return None
        if all(p.type == "text" for p in v1_out_parts):
            return "".join(p.text or "" for p in v1_out_parts)
        return v1_out_parts

    for act in v2_step.actions:
        act_v1 = _get_v1_dict(act.extensions)
        is_synthetic = act_v1.get("synthetic_observation") is True

        v2_only_act_fields = (
            "parent_action_id",
            "executor",
            "environment_name",
            "task_id",
            "task_detached",
            "errored",
            "uri",
            "approval",
            "model",
            "metrics",
            "start_time",
            "end_time",
            "modified_fields",
        )
        has_lossy_type = act.type is not None and not (is_synthetic and act.type == "internal")
        if (
            has_lossy_type
            or any(getattr(act, f) is not None for f in v2_only_act_fields)
            or _has_non_v1_extensions(act.extensions)
        ):
            _emit_lossy(
                on_finding,
                f"Dropped v2-only fields on Action {act.action_id!r}.",
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=act.action_id,
                field_path="actions",
            )

        if is_synthetic:
            raw_refs = (
                act_v1["subagent_trajectory_ref"]
                if isinstance(act_v1.get("subagent_trajectory_ref"), list)
                else None
            )
            sub_refs, canon_lossless = _downgrade_subagent_refs(
                raw_refs,
                act.canonical,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=act.action_id,
                on_finding=on_finding,
                known_embedded_ids=known_embedded_ids,
                v1_schema_version=v1_schema_version,
            )
            if act.canonical is not None and not canon_lossless:
                _emit_lossy(
                    on_finding,
                    f"Dropped v2 canonical action overlay (type={act.canonical.type!r}) "
                    f"on Action {act.action_id!r}.",
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    action_id=act.action_id,
                    field_path="actions.canonical",
                )
            content_kind: str | None = None
            if act_v1.get("observation_content_was_string") is True:
                content_kind = "string"
            elif act_v1.get("observation_content_was_string") is False:
                content_kind = "parts"
            obs_content = _convert_output_slice(
                act.output,
                content_kind=content_kind,
                empty_list_flag=act_v1.get("observation_content_was_empty_list") is True,
                action_id=act.action_id,
            )
            obs_extra = (
                _deep_copy_value(act_v1["observation_extra"])
                if isinstance(act_v1.get("observation_extra"), dict)
                else None
            )
            sort_idx = (
                act_v1["observation_result_index"]
                if type(act_v1.get("observation_result_index")) is int
                else fallback_order
            )
            fallback_order += 1
            indexed_obs_results.append(
                (
                    sort_idx,
                    len(indexed_obs_results),
                    V1ObservationResult(
                        source_call_id=None,
                        content=obs_content,
                        subagent_trajectory_ref=sub_refs,
                        extra=obs_extra,
                    ),
                )
            )
            continue

        # Non-synthetic action on a non-agent step: v1 forbids `tool_calls` outside `agent` steps.
        if source != "agent":
            _emit_lossy(
                on_finding,
                f"Stripped tool call Action {act.action_id!r} on non-agent step "
                f"(source={source!r}); converted any output into a "
                "null-source_call_id ObservationResult.",
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=act.action_id,
                field_path="actions",
            )
            sub_refs, _ = _downgrade_subagent_refs(
                None,
                act.canonical,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=act.action_id,
                on_finding=on_finding,
                known_embedded_ids=known_embedded_ids,
                v1_schema_version=v1_schema_version,
            )
            obs_content = _convert_output_slice(
                act.output,
                content_kind=None,
                empty_list_flag=False,
                action_id=act.action_id,
            )
            if obs_content is not None or sub_refs is not None:
                indexed_obs_results.append(
                    (
                        fallback_order,
                        len(indexed_obs_results),
                        V1ObservationResult(
                            source_call_id=None,
                            content=obs_content,
                            subagent_trajectory_ref=sub_refs,
                        ),
                    )
                )
                fallback_order += 1
            continue

        orig_tc_id = (
            act_v1["original_tool_call_id"]
            if isinstance(act_v1.get("original_tool_call_id"), str)
            else act.action_id
        )
        orig_fn_name = (
            act_v1["original_function_name"]
            if isinstance(act_v1.get("original_function_name"), str)
            else act.name
        )
        tc_extra = (
            _deep_copy_value(act_v1["tool_call_extra"])
            if isinstance(act_v1.get("tool_call_extra"), dict)
            else None
        )
        tool_calls.append(
            V1ToolCall(
                tool_call_id=orig_tc_id,
                function_name=orig_fn_name,
                arguments=_deep_copy_value(act.arguments) if act.arguments is not None else {},
                extra=tc_extra,
            )
        )

        # 1:N observation results descriptor list.
        raw_obs_list = act_v1.get("observation_results")
        if isinstance(raw_obs_list, list):
            all_raw_refs = [
                r
                for item in raw_obs_list
                if isinstance(item, dict) and isinstance(item.get("subagent_trajectory_ref"), list)
                for r in item["subagent_trajectory_ref"]
            ]
            _, canon_lossless = _downgrade_subagent_refs(
                all_raw_refs or None,
                act.canonical,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=act.action_id,
                on_finding=on_finding,
                v1_schema_version=v1_schema_version,
            )
            if act.canonical is not None and not canon_lossless:
                _emit_lossy(
                    on_finding,
                    f"Dropped v2 canonical action overlay (type={act.canonical.type!r}) "
                    f"on Action {act.action_id!r}.",
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    action_id=act.action_id,
                    field_path="actions.canonical",
                )
            cursor = 0
            for item in raw_obs_list:
                if not isinstance(item, dict):
                    continue
                part_count = item.get("part_count", 0)
                if type(part_count) is not int or part_count < 0:
                    part_count = 0
                slice_parts = act.output[cursor : cursor + part_count]
                cursor += part_count
                ckind = item.get("content_kind")
                obs_content = _convert_output_slice(
                    slice_parts,
                    content_kind=ckind if isinstance(ckind, str) else None,
                    empty_list_flag=ckind == "parts" and part_count == 0,
                    action_id=act.action_id,
                )
                sub_refs, _ = _downgrade_subagent_refs(
                    item.get("subagent_trajectory_ref")
                    if isinstance(item.get("subagent_trajectory_ref"), list)
                    else None,
                    None,
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    action_id=act.action_id,
                    on_finding=on_finding,
                    v1_schema_version=v1_schema_version,
                )
                res_extra = (
                    _deep_copy_value(item["extra"]) if isinstance(item.get("extra"), dict) else None
                )
                sort_idx = (
                    item["result_index"]
                    if type(item.get("result_index")) is int
                    else fallback_order
                )
                fallback_order += 1
                indexed_obs_results.append(
                    (
                        sort_idx,
                        len(indexed_obs_results),
                        V1ObservationResult(
                            source_call_id=orig_tc_id,
                            content=obs_content,
                            subagent_trajectory_ref=sub_refs,
                            extra=res_extra,
                        ),
                    )
                )
        else:
            raw_refs = (
                act_v1["subagent_trajectory_ref"]
                if isinstance(act_v1.get("subagent_trajectory_ref"), list)
                else None
            )
            sub_refs, canon_lossless = _downgrade_subagent_refs(
                raw_refs,
                act.canonical,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=act.action_id,
                on_finding=on_finding,
                known_embedded_ids=known_embedded_ids,
                v1_schema_version=v1_schema_version,
            )
            if act.canonical is not None and not canon_lossless:
                _emit_lossy(
                    on_finding,
                    f"Dropped v2 canonical action overlay (type={act.canonical.type!r}) "
                    f"on Action {act.action_id!r}.",
                    trajectory_id=trajectory_id,
                    step_id=target_step_id,
                    action_id=act.action_id,
                    field_path="actions.canonical",
                )
            ckind_1to1: str | None = None
            if act_v1.get("observation_content_was_string") is True:
                ckind_1to1 = "string"
            elif act_v1.get("observation_content_was_string") is False:
                ckind_1to1 = "parts"
            obs_content = _convert_output_slice(
                act.output,
                content_kind=ckind_1to1,
                empty_list_flag=act_v1.get("observation_content_was_empty_list") is True,
                action_id=act.action_id,
            )
            obs_extra = (
                _deep_copy_value(act_v1["observation_extra"])
                if isinstance(act_v1.get("observation_extra"), dict)
                else None
            )
            has_obs = (
                obs_content is not None
                or sub_refs is not None
                or obs_extra is not None
                or act_v1.get("has_empty_observation_result") is True
            )
            if has_obs:
                sort_idx = (
                    act_v1["observation_result_index"]
                    if type(act_v1.get("observation_result_index")) is int
                    else fallback_order
                )
                fallback_order += 1
                indexed_obs_results.append(
                    (
                        sort_idx,
                        len(indexed_obs_results),
                        V1ObservationResult(
                            source_call_id=orig_tc_id,
                            content=obs_content,
                            subagent_trajectory_ref=sub_refs,
                            extra=obs_extra,
                        ),
                    )
                )

    # Restore compaction observation / warn on native v2 compaction.
    if v2_step.compaction is not None:
        comp = v2_step.compaction
        comp_v1 = _get_v1_dict(comp.extensions)
        if isinstance(comp_v1.get("compaction_observation"), list):
            for entry_obj in comp_v1["compaction_observation"]:
                if isinstance(entry_obj, dict) and isinstance(entry_obj.get("result"), dict):
                    sort_idx = (
                        entry_obj["result_index"]
                        if type(entry_obj.get("result_index")) is int
                        else fallback_order
                    )
                    fallback_order += 1
                    try:
                        restored_res = V1ObservationResult.model_validate(
                            _deep_copy_value(entry_obj["result"]),
                            context={"atif_v1_schema_version": v1_schema_version},
                        )
                        indexed_obs_results.append(
                            (sort_idx, len(indexed_obs_results), restored_res)
                        )
                    except ValidationError:
                        _emit_lossy(
                            on_finding,
                            "Skipped invalid compaction_observation entry during v1 downgrade.",
                            trajectory_id=trajectory_id,
                            step_id=target_step_id,
                            field_path="compaction",
                        )
        elif isinstance(comp_v1.get("subagent_trajectory_ref"), list):
            comp_refs, _ = _downgrade_subagent_refs(
                comp_v1["subagent_trajectory_ref"],
                None,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                action_id=None,
                on_finding=on_finding,
                v1_schema_version=v1_schema_version,
            )
            if comp_refs:
                indexed_obs_results.append(
                    (
                        fallback_order,
                        len(indexed_obs_results),
                        V1ObservationResult(source_call_id=None, subagent_trajectory_ref=comp_refs),
                    )
                )
                fallback_order += 1
        elif step_extra is None or not isinstance(step_extra.get("context_management"), dict):
            _emit_lossy(
                on_finding,
                "Dropped native v2 Step.compaction metadata (no v1 context_management backup).",
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                field_path="compaction",
            )
        if _has_non_v1_extensions(comp.extensions):
            _emit_lossy(
                on_finding,
                "Dropped non-v1 extensions on Step.compaction.",
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                field_path="compaction.extensions",
            )

    observation: Any | None = None
    if indexed_obs_results:
        indexed_obs_results.sort(key=lambda item: (item[0], item[1]))
        observation = V1Observation(results=[res for _, _, res in indexed_obs_results])
    elif step_v1.get("empty_observation") is True:
        observation = V1Observation(results=[])

    final_tool_calls: list[Any] | None = None
    if source == "agent":
        if tool_calls:
            final_tool_calls = tool_calls
        elif step_v1.get("empty_tool_calls") is True:
            final_tool_calls = []

    metrics: Any | None = None
    if v2_step.metrics is not None:
        if source != "agent":
            _emit_lossy(
                on_finding,
                f"Stripped step.metrics on non-agent step (source={source!r}); "
                "v1 forbids metrics on non-agent steps.",
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                field_path="metrics",
            )
        else:
            metrics = _downgrade_step_metrics(
                v2_step.metrics,
                trajectory_id=trajectory_id,
                step_id=target_step_id,
                on_finding=on_finding,
            )

    raw_llm = step_v1.get("llm_call_count")
    llm_call_count: int | None = raw_llm if (type(raw_llm) is int and raw_llm >= 0) else None
    if (
        llm_call_count == 0
        and source == "agent"
        and (metrics is not None or reasoning_content is not None)
    ):
        _emit_lossy(
            on_finding,
            "Cleared llm_call_count=0 on agent step carrying metrics or "
            "reasoning_content (forbidden by ATIF v1.7+).",
            trajectory_id=trajectory_id,
            step_id=target_step_id,
            field_path="llm_call_count",
        )
        llm_call_count = None

    is_copied_context = (
        True if (force_copied_context or v2_step.original_trajectory_id is not None) else None
    )

    return V1Step(
        step_id=target_step_id,
        timestamp=timestamp,
        source=source,
        model_name=model_name,
        reasoning_effort=reasoning_effort,
        message=message,
        reasoning_content=reasoning_content,
        tool_calls=final_tool_calls,
        observation=observation,
        metrics=metrics,
        is_copied_context=is_copied_context,
        llm_call_count=llm_call_count,
        extra=step_extra,
    )


def _downgrade_entry(
    entry: TrajectoryWithSteps,
    *,
    doc: AtifTrajectoriesDocument,
    children_by_parent: dict[str, list[TrajectoryWithSteps]],
    is_embedded_child: bool,
    on_finding: FindingCallback | None,
    visiting: frozenset[str],
    depth: int = 0,
) -> list[V1Trajectory]:
    from atif.v1.agent import Agent as V1Agent
    from atif.v1.final_metrics import FinalMetrics as V1FinalMetrics
    from atif.v1.step import Step as V1Step
    from atif.v1.trajectory import Trajectory as V1TrajectoryCls

    tid = entry.trajectory_id
    if depth > MAX_SUBAGENT_DEPTH:
        raise MigrationError(
            f"Subagent nesting depth exceeds MAX_SUBAGENT_DEPTH ({MAX_SUBAGENT_DEPTH}) "
            f"at trajectory {tid!r}."
        )
    traj = entry.trajectory
    traj_v1 = _get_v1_dict(traj.extensions)
    has_v1_origin = bool(traj_v1)

    if entry._record_extra:
        keys = ", ".join(repr(k) for k in sorted(entry._record_extra))
        _emit_lossy(
            on_finding,
            f"Dropped ATIF-v2.x unknown trajectory envelope field(s) ({keys}).",
            trajectory_id=tid,
            field_path="trajectory",
        )
    for step_idx, (_, step_env_extra) in enumerate(entry._logical_step_envelopes(), 1):
        if step_env_extra:
            keys = ", ".join(repr(k) for k in sorted(step_env_extra))
            _emit_lossy(
                on_finding,
                f"Dropped ATIF-v2.x unknown step envelope field(s) ({keys}).",
                trajectory_id=tid,
                step_id=step_idx,
                field_path="step",
            )
    _warn_wire_model_extras(
        traj,
        base_path="trajectory",
        trajectory_id=tid,
        on_finding=on_finding,
    )

    # Check v2-only trajectory fields.
    if any(
        getattr(traj, f) not in (None, [])
        for f in ("version", "title", "error", "tags", "modified_fields")
    ) or _has_non_v1_extensions(traj.extensions):
        _emit_lossy(
            on_finding,
            "Dropped v2-only Trajectory fields "
            "(version/title/error/tags/modified_fields/extensions).",
            trajectory_id=tid,
            field_path="trajectory",
        )

    if (
        not is_embedded_child
        and traj.parent_trajectory_id is not None
        and not (has_v1_origin and traj.parent_reason == "continuation")
    ):
        _emit_lossy(
            on_finding,
            f"Flattened non-root trajectory {tid!r} "
            f"(parent_trajectory_id={traj.parent_trajectory_id!r}, "
            f"parent_reason={traj.parent_reason!r}) to standalone v1 Trajectory.",
            trajectory_id=tid,
            field_path="parent_trajectory_id",
        )

    # Resolve Delta Mode steps if needed, preserving inherited-prefix provenance across
    # single-hop and arbitrarily deep acyclic Delta chains so inherited steps map to
    # ``is_copied_context=True``. Propagate resolution failures as MigrationError instead
    # of silently dropping inherited prefix steps.
    effective_v2_steps: list[Step]
    inherited_prefix_count = 0
    if traj.parent_steps_excluded is True:
        effective_max_depth = max(DEFAULT_MAX_DELTA_DEPTH, len(doc.trajectories) + 1)
        try:
            effective_v2_steps = doc.resolve_delta_steps(tid, max_depth=effective_max_depth)
        except (KeyError, ValueError) as exc:
            raise MigrationError(
                f"Cannot downgrade Delta Mode trajectory {tid!r} to standalone v1: {exc}"
            ) from exc
        inherited_prefix_count = max(0, len(effective_v2_steps) - len(entry.steps))
        _emit_lossy(
            on_finding,
            f"Resolved Delta Mode prefix steps for trajectory {tid!r} during v1 downgrade.",
            trajectory_id=tid,
            field_path="parent_steps_excluded",
        )
    else:
        effective_v2_steps = list(entry.steps)
    inherited_step_ids: frozenset[int] = frozenset(
        step.step_id for step in effective_v2_steps[:inherited_prefix_count]
    )

    # Collect child trajectories: embedded subagents vs external refs vs native v2 branches.
    embedded_children_by_seg: dict[int, list[tuple[int, int, TrajectoryWithSteps]]] = {}
    native_subagent_children: list[TrajectoryWithSteps] = []
    for pos, child in enumerate(children_by_parent.get(tid, ())):
        if child.trajectory_id in visiting:
            _emit_lossy(
                on_finding,
                f"Skipped cyclic child trajectory {child.trajectory_id!r} during v1 downgrade.",
                trajectory_id=child.trajectory_id,
                field_path="parent_trajectory_id",
            )
            continue
        child_v1 = _get_v1_dict(child.trajectory.extensions)
        if child_v1.get("embedded_subagent") is True:
            seg_i = (
                child_v1["embedded_segment_index"]
                if type(child_v1.get("embedded_segment_index")) is int
                else 0
            )
            emb_i = (
                child_v1["embedded_subagent_index"]
                if type(child_v1.get("embedded_subagent_index")) is int
                else pos
            )
            embedded_children_by_seg.setdefault(seg_i, []).append((emb_i, pos, child))
        elif isinstance(child_v1.get("external_trajectory_path"), str):
            # External-file subagents remain referenced via `trajectory_path` (not embedded).
            continue
        elif child.trajectory.parent_reason == "subagent":
            native_subagent_children.append(child)
        else:
            _emit_lossy(
                on_finding,
                f"Dropped non-root v2 child trajectory {child.trajectory_id!r} "
                f"(parent_reason={child.trajectory.parent_reason!r}); "
                "ATIF v1.x cannot represent branch trees.",
                trajectory_id=child.trajectory_id,
                field_path="parent_trajectory_id",
            )

    def _build_subagents_for_segment(seg_index: int) -> list[V1Trajectory] | None:
        items = sorted(
            embedded_children_by_seg.get(seg_index, ()),
            key=lambda t: (t[0], t[1]),
        )
        targets = [c for _, _, c in items]
        if seg_index == 0:
            targets.extend(native_subagent_children)
        if not targets:
            return None
        out_subs: list[V1Trajectory] = []
        used_sub_ids: set[str] = set()
        for child in targets:
            downgraded_list = _downgrade_entry(
                child,
                doc=doc,
                children_by_parent=children_by_parent,
                is_embedded_child=True,
                on_finding=on_finding,
                visiting=visiting | {child.trajectory_id},
                depth=depth + 1,
            )
            for sub_t in downgraded_list:
                sub_tid = sub_t.trajectory_id or child.trajectory_id
                if sub_tid in used_sub_ids:
                    suffix = 2
                    while f"{sub_tid}-{suffix}" in used_sub_ids:
                        suffix += 1
                    sub_tid = f"{sub_tid}-{suffix}"
                used_sub_ids.add(sub_tid)
                if sub_t.trajectory_id != sub_tid:
                    sub_t = sub_t.model_copy(update={"trajectory_id": sub_tid})
                out_subs.append(sub_t)
        return out_subs or None

    raw_sv = traj_v1.get("schema_version")
    schema_version: V1SchemaVersion = (
        cast(V1SchemaVersion, raw_sv)
        if isinstance(raw_sv, str) and raw_sv in _VALID_V1_SCHEMA_VERSIONS
        else "ATIF-v1.8"
    )

    head_agent = _downgrade_agent(
        traj.agent,
        environments=traj.environments,
        trajectory_id=tid,
        on_finding=on_finding,
    )

    # Restore multi-segment continuation chain when recorded in `continuation_segments`.
    raw_segments = traj_v1.get("continuation_segments")
    if isinstance(raw_segments, list) and len(raw_segments) >= 2 and not is_embedded_child:
        steps_by_id = {s.step_id: s for s in effective_v2_steps}
        restored_chain: list[V1Trajectory] = []
        for seg_idx, seg_desc in enumerate(raw_segments):
            if not isinstance(seg_desc, dict):
                continue
            seg_sv_raw = seg_desc.get("schema_version")
            seg_sv: V1SchemaVersion = (
                cast(V1SchemaVersion, seg_sv_raw)
                if isinstance(seg_sv_raw, str) and seg_sv_raw in _VALID_V1_SCHEMA_VERSIONS
                else schema_version
            )
            s_start = seg_desc.get("step_id_start")
            s_end = seg_desc.get("step_id_end")
            kept_v2_steps: list[Step] = []
            if type(s_start) is int and type(s_end) is int:
                for sid in range(s_start, s_end + 1):
                    if sid in steps_by_id:
                        kept_v2_steps.append(steps_by_id[sid])

            dropped_map: dict[int, dict[str, Any]] = {}
            for d_entry in seg_desc.get("dropped_copied_steps") or ():
                if (
                    isinstance(d_entry, dict)
                    and type(d_entry.get("index")) is int
                    and isinstance(d_entry.get("step"), dict)
                ):
                    dropped_map[d_entry["index"]] = d_entry["step"]

            seg_subs = _build_subagents_for_segment(seg_idx)
            seg_embedded_ids = _collect_v1_subagent_ids(seg_subs)
            total_seg_steps = len(kept_v2_steps) + len(dropped_map)
            seg_v1_steps: list[Any] = []
            kept_idx = 0
            seg_v1_ctx = {"atif_v1_schema_version": seg_sv}
            for pos in range(total_seg_steps):
                target_sid = len(seg_v1_steps) + 1
                if pos in dropped_map:
                    step_payload = _deep_copy_value(dropped_map.pop(pos))
                    step_payload["step_id"] = target_sid
                    seg_v1_steps.append(V1Step.model_validate(step_payload, context=seg_v1_ctx))
                elif kept_idx < len(kept_v2_steps):
                    v2_s = kept_v2_steps[kept_idx]
                    kept_idx += 1
                    seg_v1_steps.append(
                        _downgrade_step(
                            v2_s,
                            target_step_id=target_sid,
                            has_v1_origin=True,
                            trajectory_id=tid,
                            on_finding=on_finding,
                            known_embedded_ids=seg_embedded_ids,
                            force_copied_context=v2_s.step_id in inherited_step_ids,
                            v1_schema_version=seg_sv,
                        )
                    )
            for leftover_pos in sorted(dropped_map):
                step_payload = _deep_copy_value(dropped_map[leftover_pos])
                step_payload["step_id"] = len(seg_v1_steps) + 1
                seg_v1_steps.append(V1Step.model_validate(step_payload, context=seg_v1_ctx))
            while kept_idx < len(kept_v2_steps):
                v2_s = kept_v2_steps[kept_idx]
                seg_v1_steps.append(
                    _downgrade_step(
                        v2_s,
                        target_step_id=len(seg_v1_steps) + 1,
                        has_v1_origin=True,
                        trajectory_id=tid,
                        on_finding=on_finding,
                        known_embedded_ids=seg_embedded_ids,
                        force_copied_context=v2_s.step_id in inherited_step_ids,
                        v1_schema_version=seg_sv,
                    )
                )
                kept_idx += 1
            if not seg_v1_steps:
                _emit_lossy(
                    on_finding,
                    f"Continuation segment {seg_idx} of {tid!r} had zero steps; "
                    "inserted placeholder system step.",
                    trajectory_id=tid,
                    field_path="steps",
                )
                seg_v1_steps.append(V1Step(step_id=1, source="system", message=""))

            if seg_idx == 0:
                seg_agent = head_agent
                seg_notes = traj.notes
                seg_extra = (
                    _deep_copy_value(traj_v1["extra"])
                    if isinstance(traj_v1.get("extra"), dict)
                    else None
                )
            else:
                seg_agent = (
                    V1Agent.model_validate(_deep_copy_value(seg_desc["agent"]))
                    if isinstance(seg_desc.get("agent"), dict)
                    else head_agent.model_copy(deep=True)
                )
                seg_notes = (
                    seg_desc.get("notes") if isinstance(seg_desc.get("notes"), str) else None
                )
                seg_extra = (
                    _deep_copy_value(seg_desc["extra"])
                    if isinstance(seg_desc.get("extra"), dict)
                    else None
                )

            seg_fm = (
                V1FinalMetrics.model_validate(_deep_copy_value(seg_desc["final_metrics"]))
                if isinstance(seg_desc.get("final_metrics"), dict)
                else None
            )
            seg_cont_ref = (
                seg_desc["continued_trajectory_ref"]
                if isinstance(seg_desc.get("continued_trajectory_ref"), str)
                else None
            )
            with _v1_schema_version_scope(seg_sv):
                restored_seg = V1TrajectoryCls(
                    schema_version=seg_sv,
                    session_id=(
                        seg_desc["session_id"]
                        if isinstance(seg_desc.get("session_id"), str)
                        else None
                    ),
                    trajectory_id=(
                        seg_desc["trajectory_id"]
                        if isinstance(seg_desc.get("trajectory_id"), str)
                        else None
                    ),
                    agent=seg_agent,
                    steps=seg_v1_steps,
                    notes=seg_notes,
                    final_metrics=seg_fm,
                    continued_trajectory_ref=seg_cont_ref,
                    extra=seg_extra,
                    subagent_trajectories=seg_subs,
                )
            restored_chain.append(
                _bump_v1_schema_version(restored_seg, trajectory_id=tid, on_finding=on_finding)
            )
        if restored_chain:
            return restored_chain

    # Single-trajectory downgrade: build embedded subagents first so native refs can validate IDs.
    out_subs = _build_subagents_for_segment(0)
    known_embedded_ids = _collect_v1_subagent_ids(out_subs)

    v1_steps: list[Any] = []
    renumbered_non_v1 = False
    for idx, v2_step in enumerate(effective_v2_steps):
        target_sid = idx + 1
        if not has_v1_origin and v2_step.step_id != target_sid:
            renumbered_non_v1 = True
        v1_steps.append(
            _downgrade_step(
                v2_step,
                target_step_id=target_sid,
                has_v1_origin=has_v1_origin,
                trajectory_id=tid,
                on_finding=on_finding,
                known_embedded_ids=known_embedded_ids,
                force_copied_context=idx < inherited_prefix_count,
                v1_schema_version=schema_version,
            )
        )
    if renumbered_non_v1:
        _emit_lossy(
            on_finding,
            f"Renumbered non-1-based step_ids to 1..{len(v1_steps)} for ATIF v1.x.",
            trajectory_id=tid,
            field_path="steps",
        )
    if not v1_steps:
        _emit_lossy(
            on_finding,
            f"Trajectory {tid!r} had zero steps; inserted placeholder system step "
            "to satisfy ATIF v1.x min_length=1.",
            trajectory_id=tid,
            field_path="steps",
        )
        v1_steps.append(V1Step(step_id=1, source="system", message=""))

    raw_out_sid = None if traj_v1.get("omitted_session_id") is True else entry.session_id
    out_session_id = None if (raw_out_sid == "" and not has_v1_origin) else raw_out_sid
    if is_embedded_child:
        out_trajectory_id: str | None = (
            traj_v1["original_trajectory_id"]
            if isinstance(traj_v1.get("original_trajectory_id"), str)
            else tid
        )
    elif traj_v1.get("omitted_trajectory_id") is True:
        out_trajectory_id = None
    elif isinstance(traj_v1.get("original_trajectory_id"), str):
        out_trajectory_id = traj_v1["original_trajectory_id"]
    else:
        out_trajectory_id = tid

    out_final_metrics: Any | None = None
    if traj.final_metrics is not None and traj_v1.get("omitted_final_metrics") is not True:
        out_final_metrics = _downgrade_final_metrics(
            traj.final_metrics,
            trajectory_id=tid,
            on_finding=on_finding,
        )

    out_cont_ref = (
        traj_v1["continued_trajectory_ref"]
        if isinstance(traj_v1.get("continued_trajectory_ref"), str)
        else None
    )
    out_extra = (
        _deep_copy_value(traj_v1["extra"]) if isinstance(traj_v1.get("extra"), dict) else None
    )

    with _v1_schema_version_scope(schema_version):
        out_traj = V1TrajectoryCls(
            schema_version=schema_version,
            session_id=out_session_id,
            trajectory_id=out_trajectory_id,
            agent=head_agent,
            steps=v1_steps,
            notes=traj.notes,
            final_metrics=out_final_metrics,
            continued_trajectory_ref=out_cont_ref,
            extra=out_extra,
            subagent_trajectories=out_subs,
        )
    return [_bump_v1_schema_version(out_traj, trajectory_id=tid, on_finding=on_finding)]


def downgrade_to_v1(
    doc: AtifTrajectoriesDocument,
    *,
    trajectory_id: str | None = None,
    on_finding: FindingCallback | None = None,
) -> list[V1Trajectory]:
    """Downgrade an ATIF v2.0 :class:`~atif.v2.documents.AtifTrajectoriesDocument` to v1.x.

    When ``trajectory_id`` is ``None`` (default), downgrades every top-level trajectory
    (``parent_trajectory_id`` is ``None`` or absent from ``doc``). Concatenated continuation
    chains carrying ``com.harborframework.v1.continuation_segments`` expand back into their
    ordered segment :class:`~atif.v1.Trajectory` list.

    Every returned :class:`~atif.v1.Trajectory` is guaranteed to pass
    ``atif.v1.Trajectory.model_validate(t.model_dump(mode="python"))``. Emits
    ``migration-lossy-downgrade`` ``WARNING`` findings whenever v2-only semantics cannot be
    represented natively in ATIF v1.x.

    Raises:
        TypeError: If ``doc`` is not an :class:`~atif.v2.documents.AtifTrajectoriesDocument`.
        MigrationError: If an explicit ``trajectory_id`` is not found in ``doc`` or if a
            Delta Mode trajectory's inherited prefix cannot be resolved.
    """
    if not isinstance(doc, AtifTrajectoriesDocument):
        raise TypeError(f"Expected AtifTrajectoriesDocument, got {type(doc).__name__}")

    by_id = {item.trajectory_id: item for item in doc.trajectories}
    children_by_parent: dict[str, list[TrajectoryWithSteps]] = {}
    for item in doc.trajectories:
        pid = item.trajectory.parent_trajectory_id
        if pid is not None and pid in by_id:
            children_by_parent.setdefault(pid, []).append(item)

    if doc.unknown_records:
        _emit_lossy(
            on_finding,
            f"Dropped {len(doc.unknown_records)} unrecognized ATIF-v2.x record(s) "
            "during v1 downgrade.",
            field_path="unknown_records",
        )
    if doc._meta_extra:
        keys = ", ".join(repr(k) for k in sorted(doc._meta_extra))
        _emit_lossy(
            on_finding,
            f"Dropped ATIF-v2.x unknown meta envelope field(s) ({keys}).",
            field_path="meta",
        )
    _warn_wire_model_extras(doc.meta, base_path="meta", on_finding=on_finding)
    if doc.meta.extensions:
        _emit_lossy(
            on_finding,
            "Dropped v2-only DocumentMeta.extensions during v1 downgrade.",
            field_path="meta.extensions",
        )

    if trajectory_id is not None:
        target = by_id.get(trajectory_id)
        if target is None:
            raise MigrationError(f"Trajectory {trajectory_id!r} not found in document.")
        targets = [target]
    else:
        targets = [
            item
            for item in doc.trajectories
            if item.trajectory.parent_trajectory_id is None
            or item.trajectory.parent_trajectory_id not in by_id
        ]
        if not targets and doc.trajectories:
            # Purely cyclic document with no root: downgrade the first trajectory with a warning.
            _emit_lossy(
                on_finding,
                "Document has no acyclic root trajectory; downgrading the first trajectory.",
                trajectory_id=doc.trajectories[0].trajectory_id,
                field_path="parent_trajectory_id",
            )
            targets = [doc.trajectories[0]]

        if doc.extensions:
            _emit_lossy(
                on_finding,
                f"Dropped {len(doc.extensions)} standalone v2 extension "
                "record(s) during v1 downgrade.",
                field_path="extensions",
            )
        for sess_rec in doc.sessions:
            sess = sess_rec.session
            if sess.title is not None or sess.tags or sess.extensions:
                _emit_lossy(
                    on_finding,
                    "Dropped v2-only Session metadata (title/tags/extensions) "
                    f"on session {sess_rec.session_id!r}.",
                    field_path="session",
                )
            if sess_rec.model_extra:
                keys = ", ".join(repr(k) for k in sorted(sess_rec.model_extra))
                _emit_lossy(
                    on_finding,
                    f"Dropped ATIF-v2.x unknown session envelope field(s) ({keys}) "
                    f"on session {sess_rec.session_id!r}.",
                    field_path="session",
                )
            _warn_wire_model_extras(sess, base_path="session", on_finding=on_finding)

    results: list[V1Trajectory] = []
    for entry in targets:
        results.extend(
            _downgrade_entry(
                entry,
                doc=doc,
                children_by_parent=children_by_parent,
                is_embedded_child=False,
                on_finding=on_finding,
                visiting=frozenset({entry.trajectory_id}),
                depth=0,
            )
        )
    return results


__all__ = [
    "MAX_CONTINUATION_SEGMENTS",
    "MAX_MEDIA_BYTES",
    "MAX_SUBAGENT_DEPTH",
    "downgrade_to_v1",
    "upgrade_v1",
]

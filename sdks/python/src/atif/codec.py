"""Format detection, streaming NDJSON/gzip I/O, sans-IO record codecs, and ``EventWriter``."""

from __future__ import annotations

import gzip
import io
import json
import os
import stat
import tempfile
import zlib
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, NoReturn, TextIO, cast

from pydantic import ValidationError

from atif.errors import (
    AtifDecodeError,
    LimitExceededError,
    UnsupportedFormatError,
    UnsupportedVersionError,
)
from atif.findings import Finding, Severity
from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument, TrajectoryWithSteps
from atif.v2.models import DocumentMeta
from atif.v2.primitives import (
    SURROGATE_RE,
    V2_SCHEMA_VERSION_RE,
    Extensions,
    assert_finite_freeform,
    assert_json_serializable,
    assert_model_json_serializable,
)
from atif.v2.records import (
    _RECORD_ADAPTER,
    AtifRecord,
    EventRecord,
    ExtensionRecord,
    MetaRecord,
    SessionRecord,
    StepRecord,
    TrajectoryRecord,
    UnknownRecord,
)

if TYPE_CHECKING:
    from atif.v1.trajectory import Trajectory as V1Trajectory

DEFAULT_MAX_LINE_BYTES = 16 * 1024 * 1024  # 16 MiB normative reader floor (SPEC.md)
DEFAULT_MAX_DOCUMENT_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 1024 * 1024 * 1024

_CHUNK_SIZE = 65_536
_MAGIC_PEEK_BYTES = 512
_UTF8_BOM = b"\xef\xbb\xbf"
_GZIP_MAGIC = b"\x1f\x8b"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_TAR_USTAR_OFFSET = 257
_TAR_USTAR_MAGIC = b"ustar"
_READER_CONTEXT: dict[str, Any] = {"protojson_ints": True}

FormatKind = Literal["v1_trajectory", "v2_events", "v2_trajectories"]
CompressionKind = Literal["none", "gzip"]
CompressOption = Literal["auto", "none", "gzip"]
EventWriterMode = Literal["a", "w", "x"]
UnknownPolicy = Literal["skip", "preserve", "error"]
FindingCallback = Callable[[Finding], None]
Source = Path | str | BinaryIO | TextIO
Dest = Path | str | BinaryIO | TextIO
LoadedDocument = "V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument"


class _JsonSyntaxDecodeError(AtifDecodeError):
    """Internal subclass distinguishing malformed JSON/UTF-8 from schema validation errors."""


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON float literal {token!r} is not permitted (RFC 8259)")


@dataclass(frozen=True, slots=True)
class ReadLimits:
    """Byte-level resource bounds enforced during detection and streaming reads.

    The default ``max_line_bytes`` (16 MiB) satisfies the ATIF v2.0 normative reader
    floor. Because :func:`dumps` and :func:`dump` serialize in-memory documents
    faithfully without automatic inline truncation (deferred to Wave 2 blob
    externalization), producers and consumers exchanging lines larger than 16 MiB
    (for example a 17 MiB system prompt) must agree on an elevated
    ``ReadLimits(max_line_bytes=...)`` across :func:`load`, :func:`loads`,
    :func:`iter_records`, and validation entry points for lossless round-tripping::

        limits = atif.ReadLimits(max_line_bytes=32 * 1024 * 1024)
        raw = atif.dumps(doc)
        reloaded = atif.loads(raw, limits=limits)

    Attributes:
        max_line_bytes: Maximum byte length of a single NDJSON line (excluding line
            terminator and optional line-1 UTF-8 BOM).
        max_document_bytes: Maximum decompressed byte length of a single ATIF document
            (enforced on both single-object v1 JSON and v2 NDJSON streams).
        max_total_bytes: Cumulative decompressed byte cap across an entire input stream
            or (in Wave 2) multi-member archive.
    """

    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES
    max_document_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES

    def __post_init__(self) -> None:
        if self.max_line_bytes <= 0:
            raise ValueError("max_line_bytes must be positive")
        if self.max_document_bytes <= 0:
            raise ValueError("max_document_bytes must be positive")
        if self.max_total_bytes <= 0:
            raise ValueError("max_total_bytes must be positive")


DEFAULT_LIMITS = ReadLimits()


def _raise_if_over_budget(byte_count: int, limits: ReadLimits) -> None:
    if byte_count > limits.max_document_bytes:
        raise LimitExceededError(
            f"Document exceeds max_document_bytes ({limits.max_document_bytes})"
        )
    if byte_count > limits.max_total_bytes:
        raise LimitExceededError(f"Input exceeds max_total_bytes ({limits.max_total_bytes})")


@dataclass(frozen=True, slots=True)
class DetectedFormat:
    """Structured result returned by :func:`detect_format`."""

    kind: FormatKind
    schema_version: str | None
    headerless: bool
    compression: CompressionKind


class _ByteReader:
    """Minimal readable binary interface used internally across stream wrappers."""

    def read(self, size: int = -1) -> bytes:  # pragma: no cover - overridden
        raise NotImplementedError


def _read_some(reader: _ByteReader, size: int) -> bytes:
    """Read up to ``size`` bytes using ``read1`` when available to avoid blocking pipes."""
    read1 = getattr(reader, "read1", None)
    if callable(read1):
        return cast(bytes, read1(size))
    return reader.read(size)


class _PrefixedByteReader(_ByteReader):
    """Prepends already-peeked bytes ahead of an underlying reader without requiring seek()."""

    def __init__(self, prefix: bytes, inner: _ByteReader) -> None:
        self._prefix = prefix
        self._pos = 0
        self._inner = inner

    def read(self, size: int = -1) -> bytes:
        if self._pos < len(self._prefix):
            if size < 0:
                head = self._prefix[self._pos :]
                self._pos = len(self._prefix)
                return head + self._inner.read(-1)
            end = min(len(self._prefix), self._pos + size)
            chunk = self._prefix[self._pos : end]
            self._pos = end
            return chunk
        return self._inner.read(size)

    def read1(self, size: int = -1) -> bytes:
        if self._pos < len(self._prefix):
            if size < 0:
                head = self._prefix[self._pos :]
                self._pos = len(self._prefix)
                return head
            end = min(len(self._prefix), self._pos + size)
            chunk = self._prefix[self._pos : end]
            self._pos = end
            return chunk
        return _read_some(self._inner, size if size >= 0 else _CHUNK_SIZE)


def _encode_text_preserving_surrogates(text: str) -> bytes:
    if SURROGATE_RE.search(text):
        text = SURROGATE_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)
    return text.encode("utf-8")


class _TextToUtf8Reader(_ByteReader):
    """Incrementally encodes a ``TextIO`` stream to UTF-8 bytes."""

    def __init__(self, inner: TextIO) -> None:
        self._inner = inner
        self._pending = b""

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size < 0:
            parts: list[bytes] = []
            if self._pending:
                parts.append(self._pending)
                self._pending = b""
            while True:
                text = self._inner.read(_CHUNK_SIZE)
                if not text:
                    break
                parts.append(_encode_text_preserving_surrogates(text))
            return b"".join(parts)

        if self._pending:
            if len(self._pending) <= size:
                out = self._pending
                self._pending = b""
                return out
            out = self._pending[:size]
            self._pending = self._pending[size:]
            return out
        text = self._inner.read(size)
        if not text:
            return b""
        encoded = _encode_text_preserving_surrogates(text)
        if len(encoded) > size:
            self._pending = encoded[size:]
            return encoded[:size]
        return encoded


class _BoundedGzipReader(_ByteReader):
    """Streaming, multi-member gzip decompressor with strict per-call output caps.

    Unlike ``gzip.GzipFile.read(n)``, this reader yields every byte decompressed prior to
    a mid-stream truncation before raising ``EOFError`` (while raising ``zlib.error`` on
    corrupt headers, CRC mismatches, or trailing garbage), discards NUL padding between or
    after members without looping, and never expands a gzip bomb beyond ``size`` bytes per
    positive-sized call.
    """

    def __init__(self, inner: _ByteReader) -> None:
        self._inner = inner
        self._decomp: Any | None = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        self._carry = b""
        self._started_member = False
        self._pending_eof = False
        self._finished = False

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size < 0:
            chunks: list[bytes] = []
            while True:
                part = self._read_chunk(_CHUNK_SIZE)
                if not part:
                    break
                chunks.append(part)
            return b"".join(chunks)
        return self._read_chunk(size)

    def _read_chunk(self, max_out: int) -> bytes:
        if self._pending_eof:
            self._pending_eof = False
            self._finished = True
            raise EOFError("Compressed gzip file ended before the end-of-stream marker was reached")
        if self._finished:
            return b""

        while True:
            decomp = self._decomp
            if decomp is not None:
                # Never re-feed `unconsumed_tail` once a member has reached `eof`;
                # `unused_data` is the sole authoritative carry-over into the next member.
                if decomp.eof:
                    self._carry = decomp.unused_data + self._carry
                    self._decomp = None
                    self._started_member = False
                    continue

                if decomp.unconsumed_tail:
                    out = decomp.decompress(decomp.unconsumed_tail, max_out)
                    if out:
                        return out
                    continue

                if self._carry:
                    raw = self._carry
                    self._carry = b""
                else:
                    raw = self._inner.read(_CHUNK_SIZE)

                if not raw:
                    if self._started_member:
                        tail = decomp.flush()
                        if tail:
                            self._pending_eof = True
                            return tail
                        self._finished = True
                        raise EOFError(
                            "Compressed gzip file ended before the end-of-stream marker was reached"
                        )
                    self._finished = True
                    return b""

                self._started_member = True
                out = decomp.decompress(raw, max_out)
                if out:
                    return out
                continue

            # Between members: discard any NUL padding and ensure >= 2 bytes before sniffing magic.
            self._carry = self._carry.lstrip(b"\x00")
            while len(self._carry) < 2:
                more = self._inner.read(_CHUNK_SIZE)
                if not more:
                    self._finished = True
                    if not self._carry:
                        return b""
                    if self._carry == b"\x1f":
                        raise EOFError("Truncated gzip member header at end of stream")
                    raise zlib.error("Trailing garbage after gzip stream")
                self._carry = (self._carry + more).lstrip(b"\x00")

            if self._carry.startswith(_GZIP_MAGIC):
                self._decomp = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
                self._started_member = False
                continue

            self._finished = True
            raise zlib.error("Trailing garbage after gzip stream")


def _peek_magic(reader: _ByteReader) -> bytes:
    """Peek up to ``_MAGIC_PEEK_BYTES`` without stalling live NDJSON pipes on small headers."""
    buf = bytearray()
    while len(buf) < _MAGIC_PEEK_BYTES:
        chunk = _read_some(reader, _MAGIC_PEEK_BYTES - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
        if (
            len(buf) >= 4
            and not buf.startswith(_GZIP_MAGIC)
            and not buf.startswith(_ZSTD_MAGIC)
            and b"\n" in buf
            and b"\x00" not in buf
            and buf.lstrip(_UTF8_BOM + b" \t\r\n").startswith(b"{")
        ):
            break
    return bytes(buf)


def _emit(on_finding: FindingCallback | None, finding: Finding) -> None:
    if on_finding is not None:
        on_finding(finding)


def _check_tar_magic(header: bytes) -> None:
    if (
        len(header) >= _TAR_USTAR_OFFSET + len(_TAR_USTAR_MAGIC)
        and header[_TAR_USTAR_OFFSET : _TAR_USTAR_OFFSET + len(_TAR_USTAR_MAGIC)]
        == _TAR_USTAR_MAGIC
    ):
        raise UnsupportedFormatError(
            "ATIF tar archives (.atif.tar.zst / .tar) are not supported in Wave 1 yet. "
            "Extract atif.jsonl first or wait for Wave 2 archive support."
        )


def _unwrap_compression(
    reader: _ByteReader, limits: ReadLimits
) -> tuple[_ByteReader, CompressionKind]:
    """Sniff magic bytes, reject zstd/tar archives, and wrap gzip streams safely."""
    header = _peek_magic(reader)
    if header.startswith(_ZSTD_MAGIC):
        raise UnsupportedFormatError(
            "Zstandard (.zst) streams are not supported in Wave 1 yet. "
            "Decompress the stream first or wait for Wave 2 zstd support."
        )
    _check_tar_magic(header)

    prefixed = _PrefixedByteReader(header, reader)
    if header.startswith(_GZIP_MAGIC):
        gz_reader = _BoundedGzipReader(prefixed)
        peek_limit = min(
            _MAGIC_PEEK_BYTES,
            limits.max_document_bytes + 1,
            limits.max_total_bytes + 1,
        )
        peek_buf = bytearray()
        deferred_err: Exception | None = None
        while len(peek_buf) < peek_limit:
            try:
                chunk = gz_reader.read(peek_limit - len(peek_buf))
            except EOFError as exc:
                if not peek_buf:
                    raise AtifDecodeError(f"Truncated gzip stream: {exc}", line=1) from exc
                deferred_err = exc
                break
            except (zlib.error, gzip.BadGzipFile) as exc:
                if not peek_buf:
                    raise AtifDecodeError(
                        f"Corrupt gzip stream (invalid header or CRC): {exc}", line=1
                    ) from exc
                deferred_err = exc
                break
            if not chunk:
                break
            peek_buf.extend(chunk)
        peeked = bytes(peek_buf)
        _check_tar_magic(peeked)
        if deferred_err is not None:
            return _PrefixedByteReader(peeked, _FailingReader(deferred_err)), "gzip"
        return _PrefixedByteReader(peeked, gz_reader), "gzip"

    return prefixed, "none"


class _FailingReader(_ByteReader):
    """Re-raises a deferred gzip error once all already-buffered bytes have been consumed."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self._raised = False

    def read(self, size: int = -1) -> bytes:
        if not self._raised:
            self._raised = True
            raise self._exc
        return b""


@contextmanager
def _open_source(
    source: Source, *, restore_seekable: bool = False
) -> Generator[tuple[_ByteReader, Path | None]]:
    """Open ``source`` as a ``_ByteReader``; ``str`` is always treated as a filesystem path."""
    if isinstance(source, (str, Path)):
        path = Path(source)
        with path.open("rb") as fh:
            yield cast(_ByteReader, fh), path
        return

    if isinstance(source, io.TextIOBase):
        saved_pos = source.tell() if (restore_seekable and source.seekable()) else None
        try:
            yield _TextToUtf8Reader(cast(TextIO, source)), None
        finally:
            if saved_pos is not None:
                source.seek(saved_pos)
        return

    saved_bin_pos = source.tell() if (restore_seekable and source.seekable()) else None
    try:
        yield cast(_ByteReader, source), None
    finally:
        if saved_bin_pos is not None:
            source.seek(saved_bin_pos)


def _strip_optional_cr(raw_line: bytes) -> bytes:
    return raw_line[:-1] if raw_line.endswith(b"\r") else raw_line


def _read_first_line_for_detect(
    reader: _ByteReader, limits: ReadLimits
) -> tuple[bytes, bytes, bool, Exception | None]:
    """Read up to the first ``b'\\n'`` without losing trailing buffered bytes.

    Returns ``(first_line_with_terminator, trailing_bytes, exceeded_line_limit, deferred_err)``.
    When line 1 exceeds ``max_line_bytes`` (while staying within ``max_document_bytes`` and
    ``max_total_bytes``), returns ``exceeded_line_limit=True`` so callers can fall through to
    Step 4 full-document v1.x JSON parsing (e.g. a minified v1 file > ``max_line_bytes``).
    """
    buf = bytearray()
    total_read = 0
    deferred_err: Exception | None = None
    byte_budget = min(limits.max_document_bytes, limits.max_total_bytes)

    while True:
        nl_idx = buf.find(b"\n")
        if nl_idx != -1:
            line_bytes = bytes(buf[: nl_idx + 1])
            trailing = bytes(buf[nl_idx + 1 :])
            payload = _strip_optional_cr(line_bytes[:-1])
            if payload.startswith(_UTF8_BOM):
                payload = payload[len(_UTF8_BOM) :]
            return line_bytes, trailing, len(payload) > limits.max_line_bytes, deferred_err

        effective_len = len(buf) - (len(_UTF8_BOM) if buf.startswith(_UTF8_BOM) else 0)
        if effective_len > limits.max_line_bytes + 1:
            return bytes(buf), b"", True, deferred_err

        remaining = byte_budget - total_read
        if remaining <= 0:
            try:
                probe = _read_some(reader, 1)
            except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
                deferred_err = exc
                break
            if probe:
                _raise_if_over_budget(total_read + len(probe), limits)
            break

        read_cap = min(_CHUNK_SIZE, remaining + 1, limits.max_line_bytes - effective_len + 3)
        try:
            chunk = _read_some(reader, max(1, read_cap))
        except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
            deferred_err = exc
            break
        if not chunk:
            break
        total_read += len(chunk)
        _raise_if_over_budget(total_read, limits)
        buf.extend(chunk)

    payload = _strip_optional_cr(bytes(buf))
    if payload.startswith(_UTF8_BOM):
        payload = payload[len(_UTF8_BOM) :]
    return bytes(buf), b"", len(payload) > limits.max_line_bytes, deferred_err


def _read_bounded_all(reader: _ByteReader, limits: ReadLimits) -> bytes:
    cap = min(limits.max_document_bytes, limits.max_total_bytes)
    buf = bytearray()
    while True:
        remaining = cap - len(buf)
        chunk = reader.read(min(_CHUNK_SIZE, remaining + 1))
        if not chunk:
            break
        buf.extend(chunk)
        _raise_if_over_budget(len(buf), limits)
    return bytes(buf)


def _check_v2_schema_version(schema_version: Any, *, line: int | None = None) -> str:
    if not isinstance(schema_version, str):
        prefix = f"line {line}: " if line is not None else ""
        raise AtifDecodeError(
            f"{prefix}meta.schema_version must be a string, got {type(schema_version).__name__}",
            line=line,
        )
    if not V2_SCHEMA_VERSION_RE.match(schema_version):
        raise UnsupportedVersionError(
            f"Unsupported ATIF schema_version {schema_version!r}; this SDK supports ATIF-v2.x.",
            schema_version=schema_version,
        )
    return schema_version


def _detect_from_reader(
    reader: _ByteReader,
    compression: CompressionKind,
    limits: ReadLimits,
) -> tuple[DetectedFormat, _ByteReader]:
    """Run the 4-step format detection rule from ``v1-migration.md`` without losing bytes."""
    first_raw, trailing, exceeded_line_limit, deferred_err = _read_first_line_for_detect(
        reader, limits
    )
    replay_inner: _ByteReader = _FailingReader(deferred_err) if deferred_err is not None else reader
    replay = _PrefixedByteReader(first_raw + trailing, replay_inner)

    if exceeded_line_limit:
        # Allow a minified single-line v1.x JSON file that exceeds max_line_bytes as long
        # as it fits within max_document_bytes / max_total_bytes; reject oversized NDJSON lines.
        if limits.max_document_bytes > limits.max_line_bytes:
            try:
                full_bytes = _read_bounded_all(replay, limits)
                stripped = (
                    full_bytes[len(_UTF8_BOM) :] if full_bytes.startswith(_UTF8_BOM) else full_bytes
                )
                detected = _detect_full_json(stripped, compression)
                if detected.kind == "v1_trajectory":
                    return detected, _PrefixedByteReader(full_bytes, _EmptyReader())
            except (AtifDecodeError, UnsupportedFormatError, EOFError, zlib.error):
                pass
        raise LimitExceededError(f"line 1: line exceeds max_line_bytes ({limits.max_line_bytes})")

    line1 = _strip_optional_cr(first_raw[:-1] if first_raw.endswith(b"\n") else first_raw)
    if line1.startswith(_UTF8_BOM):
        line1 = line1[len(_UTF8_BOM) :]
    if not line1.strip():
        try:
            full_bytes = _read_bounded_all(replay, limits)
        except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
            raise AtifDecodeError(f"Truncated or corrupt gzip stream: {exc}", line=1) from exc
        stripped = full_bytes[len(_UTF8_BOM) :] if full_bytes.startswith(_UTF8_BOM) else full_bytes
        if not stripped.strip():
            raise AtifDecodeError("Empty ATIF input.", line=1)
        return _detect_full_json(stripped, compression), _PrefixedByteReader(
            full_bytes, _EmptyReader()
        )

    parsed_line1: Any = None
    line1_is_json = False
    try:
        parsed_line1 = json.loads(line1.decode("utf-8"), parse_constant=_reject_json_constant)
        line1_is_json = True
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        line1_is_json = False

    if line1_is_json and isinstance(parsed_line1, dict):
        rec_type = parsed_line1.get("type")
        # Step 1: Line 1 JSON with type == "meta" -> ATIF v2 NDJSON.
        if rec_type == "meta":
            meta = parsed_line1.get("meta")
            if not isinstance(meta, dict):
                raise AtifDecodeError("line 1: 'meta' record requires a 'meta' object.", line=1)
            schema_version = _check_v2_schema_version(meta.get("schema_version"), line=1)
            doc_type = meta.get("document_type")
            if doc_type == "events":
                return (
                    DetectedFormat(
                        kind="v2_events",
                        schema_version=schema_version,
                        headerless=False,
                        compression=compression,
                    ),
                    replay,
                )
            if doc_type == "trajectories":
                return (
                    DetectedFormat(
                        kind="v2_trajectories",
                        schema_version=schema_version,
                        headerless=False,
                        compression=compression,
                    ),
                    replay,
                )
            raise UnsupportedFormatError(
                f"Unsupported ATIF v2 document_type {doc_type!r}; "
                "expected 'events' or 'trajectories'."
            )

        # Step 2: Line 1 JSON with schema_version starting with "ATIF-v1" -> minified v1.x.
        sv = parsed_line1.get("schema_version")
        if isinstance(sv, str) and sv.startswith("ATIF-v1"):
            return (
                DetectedFormat(
                    kind="v1_trajectory",
                    schema_version=sv,
                    headerless=False,
                    compression=compression,
                ),
                replay,
            )

        # Step 3: Line 1 JSON with type == "event" -> headerless v2 events stream.
        if rec_type == "event":
            return (
                DetectedFormat(
                    kind="v2_events",
                    schema_version=None,
                    headerless=True,
                    compression=compression,
                ),
                replay,
            )

    # Step 4: Parse full file as a single JSON document (pretty-printed ATIF v1.x).
    try:
        full_bytes = _read_bounded_all(replay, limits)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        raise AtifDecodeError(f"Truncated or corrupt gzip stream: {exc}", line=1) from exc

    stripped = full_bytes[len(_UTF8_BOM) :] if full_bytes.startswith(_UTF8_BOM) else full_bytes
    detected = _detect_full_json(stripped, compression)
    return detected, _PrefixedByteReader(full_bytes, _EmptyReader())


class _EmptyReader(_ByteReader):
    def read(self, size: int = -1) -> bytes:
        return b""


def _detect_full_json(raw: bytes, compression: CompressionKind) -> DetectedFormat:
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise AtifDecodeError(f"Failed to parse ATIF input as JSON: {exc}", line=1) from exc

    if not isinstance(doc, dict):
        raise UnsupportedFormatError(
            f"Expected top-level JSON object for ATIF document, got {type(doc).__name__}."
        )

    if doc.get("type") == "meta" and isinstance(doc.get("meta"), dict):
        meta_sv = doc["meta"].get("schema_version")
        if isinstance(meta_sv, str):
            if V2_SCHEMA_VERSION_RE.match(meta_sv):
                raise UnsupportedFormatError(
                    f"Pretty-printed {meta_sv!r} JSON is not supported; ATIF v2 documents "
                    "must use single-line NDJSON records."
                )
            raise UnsupportedVersionError(
                f"Unsupported ATIF schema_version {meta_sv!r}; this SDK supports ATIF-v2.x.",
                schema_version=meta_sv,
            )

    sv = doc.get("schema_version")
    if isinstance(sv, str):
        if sv.startswith("ATIF-v1"):
            return DetectedFormat(
                kind="v1_trajectory",
                schema_version=sv,
                headerless=False,
                compression=compression,
            )
        if V2_SCHEMA_VERSION_RE.match(sv):
            raise UnsupportedFormatError(
                f"Pretty-printed or single-object {sv!r} JSON is not supported; ATIF v2 "
                "documents must use single-line NDJSON records."
            )
        if sv.startswith("ATIF-v"):
            raise UnsupportedVersionError(
                f"Unsupported ATIF schema_version {sv!r}.",
                schema_version=sv,
            )
    if "steps" in doc or "agent" in doc:
        return DetectedFormat(
            kind="v1_trajectory",
            schema_version=None,
            headerless=False,
            compression=compression,
        )
    raise UnsupportedFormatError("Input is not a recognized ATIF v1.x or v2.0 document.")


def detect_format(source: Source, *, limits: ReadLimits = DEFAULT_LIMITS) -> DetectedFormat:
    """Detect ATIF format and compression using magic bytes and the normative 4-step rule.

    When ``source`` is a seekable stream, its stream position is restored before returning.
    ``str`` arguments are always interpreted as filesystem paths.
    """
    with _open_source(source, restore_seekable=True) as (raw_reader, _):
        unwrapped, compression = _unwrap_compression(raw_reader, limits)
        detected, _ = _detect_from_reader(unwrapped, compression, limits)
        return detected


def _sanitize_surrogates(root: Any) -> tuple[Any, bool]:
    """Iteratively replace lone UTF-16 surrogates with ``U+FFFD`` without recursion limits."""
    changed = False
    if type(root) is str:
        if SURROGATE_RE.search(root):
            return SURROGATE_RE.sub("\ufffd", root), True
        return root, False
    if type(root) not in (list, dict):
        return root, False

    sentinel: list[Any] = [root]
    stack: list[tuple[Any, Any, Any]] = [(sentinel, 0, root)]
    while stack:
        parent, slot, current = stack.pop()
        cur_type = type(current)
        if cur_type is str:
            if SURROGATE_RE.search(current):
                parent[slot] = SURROGATE_RE.sub("\ufffd", current)
                changed = True
        elif cur_type is list:
            copied_list = list(current)
            parent[slot] = copied_list
            for idx, item in enumerate(copied_list):
                if type(item) in (str, list, dict):
                    stack.append((copied_list, idx, item))
        elif cur_type is dict:
            copied_dict: dict[Any, Any] = {}
            parent[slot] = copied_dict
            for key, item in current.items():
                out_key = key
                if type(key) is str and SURROGATE_RE.search(key):
                    out_key = SURROGATE_RE.sub("\ufffd", key)
                    changed = True
                copied_dict[out_key] = item
                if type(item) in (str, list, dict):
                    stack.append((copied_dict, out_key, item))
    return (sentinel[0] if changed else root), changed


def _maybe_raise_unsupported_version(parsed: Any) -> None:
    if isinstance(parsed, dict) and parsed.get("type") == "meta":
        meta = parsed.get("meta")
        if isinstance(meta, dict):
            sv = meta.get("schema_version")
            if isinstance(sv, str) and not V2_SCHEMA_VERSION_RE.match(sv):
                raise UnsupportedVersionError(
                    f"Unsupported ATIF schema_version {sv!r}; this SDK supports ATIF-v2.x.",
                    schema_version=sv,
                )


def _parse_record_internal(
    line_data: bytes | str,
    *,
    line: int | None = None,
    on_finding: FindingCallback | None = None,
) -> AtifRecord:
    prefix = f"line {line}: " if line is not None else ""
    raw_bytes: bytes
    if isinstance(line_data, str):
        if SURROGATE_RE.search(line_data):
            sanitized_text = SURROGATE_RE.sub("\ufffd", line_data)
            _emit(
                on_finding,
                Finding(
                    rule_id="reader-replaced-surrogate",
                    severity=Severity.WARNING,
                    message="Replaced lone UTF-16 surrogate(s) with U+FFFD.",
                    line=line,
                ),
            )
            raw_bytes = sanitized_text.encode("utf-8")
        else:
            raw_bytes = line_data.encode("utf-8")
    else:
        raw_bytes = line_data

    try:
        record = _RECORD_ADAPTER.validate_json(raw_bytes, context=_READER_CONTEXT)
    except RecursionError as exc:
        raise AtifDecodeError(
            f"{prefix}Nesting depth limit exceeded while parsing ATIF record: {exc}",
            line=line,
        ) from exc
    except ValidationError as exc:
        # Handle special cases without penalizing the fast Rust path:
        # 1. Distinguish JSON syntax / UTF-8 errors from schema validation errors.
        # 2. Reject non-standard RFC 8259 float tokens (NaN / Infinity).
        # 3. Raise UnsupportedVersionError on non-v2 `meta.schema_version`.
        # 4. Replace lone UTF-16 surrogate escapes rejected by jiter with U+FFFD
        #    (emitting `reader-replaced-surrogate`).
        try:
            text = raw_bytes.decode("utf-8")
            parsed = json.loads(text, parse_constant=_reject_json_constant)
        except RecursionError as rec_exc:
            raise AtifDecodeError(
                f"{prefix}Nesting depth limit exceeded while parsing ATIF record: {rec_exc}",
                line=line,
            ) from rec_exc
        except (UnicodeDecodeError, json.JSONDecodeError) as json_exc:
            raise _JsonSyntaxDecodeError(
                f"{prefix}Invalid ATIF JSON: {json_exc}", line=line
            ) from json_exc
        except ValueError as const_exc:
            raise AtifDecodeError(f"{prefix}{const_exc}", line=line) from const_exc

        _maybe_raise_unsupported_version(parsed)

        sanitized, replaced = _sanitize_surrogates(parsed)
        if replaced:
            _emit(
                on_finding,
                Finding(
                    rule_id="reader-replaced-surrogate",
                    severity=Severity.WARNING,
                    message="Replaced lone UTF-16 surrogate escape(s) with U+FFFD.",
                    line=line,
                ),
            )
            try:
                return _RECORD_ADAPTER.validate_python(sanitized, context=_READER_CONTEXT)
            except RecursionError as rec_exc:
                raise AtifDecodeError(
                    f"{prefix}Nesting depth limit exceeded while parsing ATIF record: {rec_exc}",
                    line=line,
                ) from rec_exc
            except ValidationError as inner_exc:
                _maybe_raise_unsupported_version(sanitized)
                raise AtifDecodeError(
                    f"{prefix}Invalid ATIF record: {inner_exc}", line=line
                ) from inner_exc

        raise AtifDecodeError(f"{prefix}Invalid ATIF record: {exc}", line=line) from exc

    # `jiter` accepts non-standard NaN / Infinity tokens inside free-form dicts and model_extra.
    # Cheap C-speed ASCII pre-check skips the tree walk whenever neither token appears in the line.
    if b"NaN" in raw_bytes or b"Infinity" in raw_bytes:
        try:
            assert_finite_freeform(record)
        except ValueError as exc:
            raise AtifDecodeError(
                f"{prefix}Non-standard JSON float literal is not permitted (RFC 8259): {exc}",
                line=line,
            ) from exc

    return record


def parse_record(
    line: bytes | str,
    *,
    on_finding: FindingCallback | None = None,
) -> AtifRecord:
    """Parse one NDJSON line into an :data:`~atif.v2.records.AtifRecord` in lenient Reader mode.

    Accepts ``protojson`` decimal-string integers, normalizes explicit ``null`` on optional
    default-list fields to omitted, preserves unknown fields in ``model_extra``, routes
    unrecognized record ``type`` values to :class:`~atif.v2.records.UnknownRecord`, rejects
    non-standard RFC 8259 ``NaN``/``Infinity`` tokens, and replaces lone UTF-16 surrogate
    escapes with ``U+FFFD`` (emitting ``reader-replaced-surrogate``).
    """
    return _parse_record_internal(line, line=None, on_finding=on_finding)


def dump_record(record: AtifRecord) -> bytes:
    """Serialize one :data:`~atif.v2.records.AtifRecord` to compact UTF-8 JSON (no trailing LF)."""
    assert_model_json_serializable(record)
    return record.model_dump_json(exclude_none=True).encode("utf-8")


def _iter_physical_lines(
    reader: _ByteReader,
    *,
    limits: ReadLimits,
    allow_truncated_gzip: bool,
    on_finding: FindingCallback | None,
) -> Iterator[tuple[int, bytes, bool]]:
    """Yield ``(line_no, raw_line, terminated)`` split strictly on ``b'\\n'`` under ``limits``.

    Enforces ``max_line_bytes`` per line and ``min(max_document_bytes, max_total_bytes)``
    across the stream. Only ``EOFError`` (never ``zlib.error``) is treated as a recoverable
    truncated gzip tail when ``allow_truncated_gzip=True``.
    """
    buf = bytearray()
    total_bytes = 0
    line_no = 0
    bom_checked = False
    byte_budget = min(limits.max_document_bytes, limits.max_total_bytes)

    def _prepare_line(raw: bytes, current_line: int) -> bytes:
        nonlocal bom_checked
        cleaned = _strip_optional_cr(raw)
        if not bom_checked:
            bom_checked = True
            if cleaned.startswith(_UTF8_BOM):
                cleaned = cleaned[len(_UTF8_BOM) :]
                _emit(
                    on_finding,
                    Finding(
                        rule_id="reader-stripped-bom",
                        severity=Severity.INFO,
                        message="Stripped leading UTF-8 BOM on line 1.",
                        line=current_line,
                    ),
                )
        if len(cleaned) > limits.max_line_bytes:
            raise LimitExceededError(
                f"line {current_line}: line length ({len(cleaned)} bytes) exceeds "
                f"max_line_bytes ({limits.max_line_bytes})"
            )
        return cleaned

    def _drain_complete_lines() -> Iterator[tuple[int, bytes, bool]]:
        nonlocal line_no
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                break
            line_no += 1
            raw = bytes(buf[:nl_idx])
            del buf[: nl_idx + 1]
            cleaned = _prepare_line(raw, line_no)
            if cleaned.strip():
                yield line_no, cleaned, True

    while True:
        yield from _drain_complete_lines()

        pending_bom = (
            len(_UTF8_BOM) if (not bom_checked and bytes(buf).startswith(_UTF8_BOM)) else 0
        )
        effective_len = len(buf) - pending_bom
        if effective_len > limits.max_line_bytes + 1:
            raise LimitExceededError(
                f"line {line_no + 1}: line exceeds max_line_bytes ({limits.max_line_bytes})"
            )

        remaining = byte_budget - total_bytes
        if remaining <= 0:
            try:
                probe = _read_some(reader, 1)
            except EOFError as exc:
                if allow_truncated_gzip:
                    yield from _drain_complete_lines()
                    _emit(
                        on_finding,
                        Finding(
                            rule_id="reader-truncated-tail",
                            severity=Severity.WARNING,
                            message=f"Ignored truncated gzip tail in events stream: {exc}",
                            line=line_no + 1,
                        ),
                    )
                    return
                raise AtifDecodeError(
                    f"line {line_no + 1}: truncated gzip stream: {exc}",
                    line=line_no + 1,
                ) from exc
            except (zlib.error, gzip.BadGzipFile) as exc:
                raise AtifDecodeError(
                    f"line {line_no + 1}: corrupt gzip stream: {exc}",
                    line=line_no + 1,
                ) from exc
            if probe:
                _raise_if_over_budget(total_bytes + len(probe), limits)
            break

        read_cap = min(_CHUNK_SIZE, remaining + 1, limits.max_line_bytes - effective_len + 3)
        try:
            chunk = _read_some(reader, max(1, read_cap))
        except EOFError as exc:
            if allow_truncated_gzip:
                yield from _drain_complete_lines()
                _emit(
                    on_finding,
                    Finding(
                        rule_id="reader-truncated-tail",
                        severity=Severity.WARNING,
                        message=f"Ignored truncated gzip tail in events stream: {exc}",
                        line=line_no + 1,
                    ),
                )
                return
            raise AtifDecodeError(
                f"line {line_no + 1}: truncated gzip stream: {exc}",
                line=line_no + 1,
            ) from exc
        except (zlib.error, gzip.BadGzipFile) as exc:
            raise AtifDecodeError(
                f"line {line_no + 1}: corrupt gzip stream: {exc}",
                line=line_no + 1,
            ) from exc

        if not chunk:
            break
        total_bytes += len(chunk)
        _raise_if_over_budget(total_bytes, limits)
        buf.extend(chunk)

    if buf:
        line_no += 1
        cleaned = _prepare_line(bytes(buf), line_no)
        if cleaned.strip():
            yield line_no, cleaned, False


def _validate_unknown_policy(unknown: str) -> None:
    if unknown not in ("skip", "preserve", "error"):
        raise ValueError(
            f"Invalid unknown policy {unknown!r}; expected 'skip', 'preserve', or 'error'."
        )


def _iter_v2_records_from_reader(
    reader: _ByteReader,
    *,
    kind: Literal["v2_events", "v2_trajectories"],
    unknown: UnknownPolicy,
    on_finding: FindingCallback | None,
    limits: ReadLimits,
    on_late_meta: Callable[[MetaRecord], None] | None = None,
) -> Iterator[AtifRecord]:
    is_events = kind == "v2_events"
    truncated_gzip_emitted = False

    def _forward_finding(finding: Finding) -> None:
        nonlocal truncated_gzip_emitted
        if finding.rule_id == "reader-truncated-tail":
            truncated_gzip_emitted = True
        _emit(on_finding, finding)

    line_iter = _iter_physical_lines(
        reader,
        limits=limits,
        allow_truncated_gzip=is_events,
        on_finding=_forward_finding,
    )

    seen_meta = False
    first_schema_version: str | None = None
    emitted_any = False

    # Parse and yield valid records immediately without lookahead so live pipes
    # receive flushed events while producers are idle. Only peek ahead on
    # decode failure in `v2_events` to distinguish a crash-truncated final line
    # (`reader-truncated-tail`) from mid-stream corruption.
    for line_no, raw_line, terminated in line_iter:
        try:
            record = _parse_record_internal(raw_line, line=line_no, on_finding=on_finding)
        except AtifDecodeError as exc:
            is_unparseable_or_unterminated = (not terminated) or isinstance(
                exc, _JsonSyntaxDecodeError
            )
            if is_events and is_unparseable_or_unterminated:
                nxt = next(line_iter, None)
                if nxt is None:
                    if not truncated_gzip_emitted:
                        _emit(
                            on_finding,
                            Finding(
                                rule_id="reader-truncated-tail",
                                severity=Severity.WARNING,
                                message=f"Ignored unparseable final line in events stream: {exc}",
                                line=line_no,
                            ),
                        )
                    return
            raise

        if isinstance(record, MetaRecord):
            expected_doc_type = "events" if is_events else "trajectories"
            if record.meta.document_type != expected_doc_type:
                raise AtifDecodeError(
                    f"line {line_no}: expected meta.document_type {expected_doc_type!r}, "
                    f"got {record.meta.document_type!r}",
                    line=line_no,
                )
            if is_events:
                if not seen_meta and not emitted_any:
                    seen_meta = True
                    first_schema_version = record.meta.schema_version
                    emitted_any = True
                    yield record
                else:
                    if (
                        first_schema_version is not None
                        and record.meta.schema_version != first_schema_version
                    ):
                        raise AtifDecodeError(
                            f"line {line_no}: conflicting meta.schema_version "
                            f"{record.meta.schema_version!r} (expected {first_schema_version!r})",
                            line=line_no,
                        )
                    if not seen_meta:
                        first_schema_version = record.meta.schema_version
                        if on_late_meta is not None:
                            on_late_meta(record)
                    seen_meta = True
                    _emit(
                        on_finding,
                        Finding(
                            rule_id="reader-repeated-meta",
                            severity=Severity.INFO,
                            message="Ignored repeated compatible 'meta' record in events stream.",
                            line=line_no,
                        ),
                    )
            else:
                if seen_meta or emitted_any:
                    raise AtifDecodeError(
                        f"line {line_no}: duplicate 'meta' record is not allowed in "
                        "trajectories documents.",
                        line=line_no,
                    )
                seen_meta = True
                first_schema_version = record.meta.schema_version
                emitted_any = True
                yield record
        elif isinstance(record, UnknownRecord):
            if unknown == "skip":
                _emit(
                    on_finding,
                    Finding(
                        rule_id="reader-skipped-unknown-record",
                        severity=Severity.INFO,
                        message=f"Skipped unknown ATIF record type {record.type!r}.",
                        line=line_no,
                    ),
                )
            elif unknown == "error":
                raise AtifDecodeError(
                    f"line {line_no}: unknown ATIF record type {record.type!r}",
                    line=line_no,
                )
            else:
                emitted_any = True
                yield record
        else:
            if is_events and not seen_meta and not emitted_any and isinstance(record, EventRecord):
                _emit(
                    on_finding,
                    Finding(
                        rule_id="reader-headerless-stream",
                        severity=Severity.INFO,
                        message=(
                            "Accepted headerless ATIF v2 events stream (missing line-1 'meta')."
                        ),
                        line=line_no,
                    ),
                )
            emitted_any = True
            yield record


def iter_records(
    source: Source,
    *,
    format: FormatKind | None = None,
    unknown: UnknownPolicy = "skip",
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> Iterator[AtifRecord]:
    """Stream :data:`~atif.v2.records.AtifRecord` objects from an ATIF v2 NDJSON source."""
    _validate_unknown_policy(unknown)
    if format == "v1_trajectory":
        raise UnsupportedFormatError(
            "iter_records() only supports ATIF v2 NDJSON streams ('v2_events' or "
            "'v2_trajectories'); use load() for ATIF v1.x JSON documents."
        )

    with _open_source(source, restore_seekable=False) as (raw_reader, _):
        unwrapped, compression = _unwrap_compression(raw_reader, limits)
        if format is None:
            detected, stream = _detect_from_reader(unwrapped, compression, limits)
            if detected.kind == "v1_trajectory":
                raise UnsupportedFormatError(
                    "iter_records() only supports ATIF v2 NDJSON streams ('v2_events' or "
                    "'v2_trajectories'); use load() for ATIF v1.x JSON documents."
                )
            kind: Literal["v2_events", "v2_trajectories"] = detected.kind
        else:
            kind = format
            stream = unwrapped

        yield from _iter_v2_records_from_reader(
            stream,
            kind=kind,
            unknown=unknown,
            on_finding=on_finding,
            limits=limits,
        )


def _resolve_compress(dest: Dest, compress: CompressOption) -> Literal["none", "gzip"]:
    if compress not in ("auto", "none", "gzip"):
        raise ValueError(
            f"Invalid compress option {compress!r}; expected 'auto', 'none', or 'gzip'."
        )
    if compress == "auto":
        if isinstance(dest, (str, Path)) and str(dest).lower().endswith(".gz"):
            return "gzip"
        return "none"
    return compress


def _target_file_mode(dest_path: Path) -> int:
    """Return existing file mode for ``dest_path``, or ``0o666 & ~umask`` for new files."""
    try:
        return stat.S_IMODE(dest_path.stat().st_mode)
    except FileNotFoundError:
        pass
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("Umask:"):
                return 0o666 & ~int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    # Fallback only reached when /proc/self/status is unavailable (non-Linux);
    # os.umask() is process-global and not thread-safe.
    current = os.umask(0o022)
    os.umask(current)
    return 0o666 & ~current


@contextmanager
def _open_dest_writer(
    dest: Dest, *, atomic: bool, compress: CompressOption
) -> Generator[tuple[Callable[[bytes], Any], Callable[[], None]]]:
    mode = _resolve_compress(dest, compress)

    if isinstance(dest, io.TextIOBase):
        if mode == "gzip":
            raise ValueError("Cannot write gzip-compressed bytes to a text stream.")
        text_dest = cast(TextIO, dest)
        yield (lambda data: _write_text(text_dest, data)), text_dest.flush
        return

    if isinstance(dest, (str, Path)):
        dest_path = Path(dest)
        if atomic:
            target_mode = _target_file_mode(dest_path)
            fd, tmp_name = tempfile.mkstemp(
                dir=dest_path.parent,
                prefix=f".{dest_path.name}.",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as raw_fh:
                    if mode == "gzip":
                        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz:
                            yield gz.write, gz.flush
                    else:
                        yield raw_fh.write, raw_fh.flush
                    raw_fh.flush()
                    if hasattr(os, "fchmod"):
                        os.fchmod(raw_fh.fileno(), target_mode)
                    os.fsync(raw_fh.fileno())
                if not hasattr(os, "fchmod"):
                    os.chmod(tmp_path, target_mode)
                os.replace(tmp_path, dest_path)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
            return

        with dest_path.open("wb") as raw_fh:
            if mode == "gzip":
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz:
                    yield gz.write, gz.flush
            else:
                yield raw_fh.write, raw_fh.flush
        return

    bin_dest = cast(BinaryIO, dest)
    if mode == "gzip":
        with gzip.GzipFile(filename="", mode="wb", fileobj=bin_dest, mtime=0) as gz:
            yield gz.write, gz.flush
    else:
        yield bin_dest.write, bin_dest.flush


def _write_text(dest: TextIO, data: bytes) -> None:
    dest.write(data.decode("utf-8"))


def write_records(
    records: Iterable[AtifRecord],
    dest: Dest,
    *,
    atomic: bool = True,
    compress: CompressOption = "auto",
) -> None:
    """Write ``records`` as canonical single-line UTF-8 NDJSON (optionally gzip-compressed).

    When ``dest`` is a filesystem path and ``atomic=True``, output is written to a sibling
    temporary file, flushed and ``fsync``ed, assigned either the existing target mode or
    ``0o666 & ~umask``, and atomically moved into place with ``os.replace``. Gzip output
    sets ``filename=""`` and ``mtime=0`` for byte-for-byte determinism.
    """
    with _open_dest_writer(dest, atomic=atomic, compress=compress) as (write_fn, flush_fn):
        for record in records:
            write_fn(dump_record(record) + b"\n")
        flush_fn()


def _stream_already_has_content(stream: BinaryIO | TextIO) -> bool:
    """Return ``True`` when an open stream is already positioned past byte 0 or in append mode."""
    seekable_fn = getattr(stream, "seekable", None)
    is_seekable = bool(seekable_fn()) if callable(seekable_fn) else False
    if is_seekable:
        try:
            return stream.tell() > 0
        except OSError:
            pass
    stream_mode = getattr(stream, "mode", "")
    return isinstance(stream_mode, str) and "a" in stream_mode


def _verify_existing_events_file(dest_path: Path, *, schema_version: str) -> None:
    """Verify an existing uncompressed events file is safe to append without duplicating ``meta``.

    Checks line 1 (bounded by ``DEFAULT_LIMITS.max_line_bytes``) for a compatible
    ``MetaRecord`` (``document_type == "events"`` and matching ``schema_version``) and verifies
    the file ends cleanly on ``b'\\n'`` so appending never embeds a crash-truncated partial line
    in the middle of the stream.
    """
    max_read = DEFAULT_LIMITS.max_line_bytes + len(_UTF8_BOM) + 3
    with dest_path.open("rb") as existing_fh:
        raw_line1 = existing_fh.readline(max_read)
        if not raw_line1:
            return
        has_nl = raw_line1.endswith(b"\n")
        line1 = _strip_optional_cr(raw_line1[:-1] if has_nl else raw_line1)
        if line1.startswith(_UTF8_BOM):
            line1 = line1[len(_UTF8_BOM) :]
        if len(line1) > DEFAULT_LIMITS.max_line_bytes:
            raise LimitExceededError(
                f"line 1: existing header exceeds max_line_bytes ({DEFAULT_LIMITS.max_line_bytes})"
            )
        parsed = _parse_record_internal(line1, line=1, on_finding=None)
        if not isinstance(parsed, MetaRecord):
            raise AtifDecodeError(
                f"line 1: cannot append to {dest_path}: expected line-1 'meta' record, "
                f"got {parsed.type!r}",
                line=1,
            )
        if parsed.meta.document_type != "events":
            raise AtifDecodeError(
                f"line 1: cannot append to {dest_path}: expected meta.document_type 'events', "
                f"got {parsed.meta.document_type!r}",
                line=1,
            )
        if parsed.meta.schema_version != schema_version:
            raise AtifDecodeError(
                f"line 1: cannot append to {dest_path}: conflicting meta.schema_version "
                f"{parsed.meta.schema_version!r} (expected {schema_version!r})",
                line=1,
            )
        existing_fh.seek(-1, os.SEEK_END)
        if existing_fh.read(1) != b"\n":
            raise ValueError(
                f"Cannot append to {dest_path}: file does not end with a newline "
                "(possible crash-truncated tail). Rotate to a fresh event shard per restart "
                "(for example events-002.atif-e.jsonl) instead of appending into a partial line."
            )


class EventWriter:
    """Streaming ATIF v2.0 Event Producer writing line-1 ``meta`` and flushed NDJSON events.

    Write modes (``mode``):
        * ``"a"`` (default — safe resume/append): Creates the file and writes line-1 ``meta``
          if the target path does not exist or is empty. On an existing non-empty uncompressed
          path, verifies line-1 ``meta`` compatibility (``document_type == "events"`` and
          matching ``schema_version``) and trailing newline termination, then appends without
          emitting a duplicate ``meta``. On an existing non-empty gzip path, appends a fresh
          gzip member without a duplicate ``meta`` (read seamlessly as multi-member gzip).
          On a caller-owned stream that is already positioned past byte 0 or opened in append
          mode, skips emitting a duplicate ``meta``.
        * ``"w"`` (explicit overwrite): Truncates any existing file and writes a fresh line-1
          ``meta`` header.
        * ``"x"`` (exclusive create): Fails with :class:`FileExistsError` if the path already
          exists; otherwise creates it and writes line-1 ``meta``.

    Restart & crash-recovery guidance:
        If a harness crashes mid-line leaving an unterminated tail, ``mode="a"`` refuses to
        append with :class:`ValueError` so the partial line is never embedded mid-file. For
        resilient restarts after crashes, rotate to a new monotonically named shard per run
        (e.g. ``events-001.atif-e.jsonl``, ``events-002.atif-e.jsonl``) with ``mode="x"`` or
        ``mode="a"``; shard readers tolerate a truncated tail on an older shard while
        preserving every preceding event.
    """

    def __init__(
        self,
        dest: Dest,
        *,
        create_time: str | None = None,
        schema_version: str = "ATIF-v2.0",
        auto_seq: bool = False,
        extensions: Extensions | None = None,
        compress: CompressOption = "auto",
        mode: EventWriterMode = "a",
    ) -> None:
        if mode not in ("a", "w", "x"):
            raise ValueError(f"Invalid EventWriter mode {mode!r}; expected 'a', 'w', or 'x'.")
        self._auto_seq = auto_seq
        self._seq = 0
        self._closed = False
        self._stack = ExitStack()
        self._owned_raw: BinaryIO | None = None
        self._text_dest: TextIO | None = None
        self._bin_dest: BinaryIO | None = None

        compress_kind = _resolve_compress(dest, compress)
        header = MetaRecord(
            meta=DocumentMeta(
                schema_version=schema_version,
                document_type="events",
                create_time=create_time,
                extensions=extensions,
            )
        )
        header_bytes = dump_record(header) + b"\n"
        write_header = True

        try:
            if isinstance(dest, io.TextIOBase):
                if compress_kind == "gzip":
                    raise ValueError("Cannot write gzip-compressed bytes to a text stream.")
                text_dest = cast(TextIO, dest)
                if mode == "a" and _stream_already_has_content(text_dest):
                    write_header = False
                self._text_dest = text_dest
            elif isinstance(dest, (str, Path)):
                dest_path = Path(dest)
                if mode == "w":
                    open_mode = "wb"
                elif mode == "x":
                    open_mode = "xb"
                else:
                    existing_size = dest_path.stat().st_size if dest_path.exists() else 0
                    if existing_size > 0:
                        if compress_kind == "none":
                            _verify_existing_events_file(dest_path, schema_version=schema_version)
                        write_header = False
                    open_mode = "ab"
                raw_fh = self._stack.enter_context(dest_path.open(open_mode))  # noqa: SIM115
                self._owned_raw = raw_fh
                if compress_kind == "gzip":
                    gz = self._stack.enter_context(
                        gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0)
                    )
                    self._bin_dest = cast(BinaryIO, gz)
                else:
                    self._bin_dest = raw_fh
            else:
                bin_fh = cast(BinaryIO, dest)
                if mode == "a" and _stream_already_has_content(bin_fh):
                    write_header = False
                if compress_kind == "gzip":
                    gz = self._stack.enter_context(
                        gzip.GzipFile(filename="", mode="wb", fileobj=bin_fh, mtime=0)
                    )
                    self._bin_dest = cast(BinaryIO, gz)
                else:
                    self._bin_dest = bin_fh

            if write_header:
                self._write_raw(header_bytes)
                self.flush()
        except BaseException:
            self.close()
            raise

    def _write_raw(self, payload: bytes) -> None:
        if self._text_dest is not None:
            self._text_dest.write(payload.decode("utf-8"))
        elif self._bin_dest is not None:
            self._bin_dest.write(payload)

    def write(self, record: EventRecord | ExtensionRecord) -> None:
        """Write and flush one :class:`EventRecord` or :class:`ExtensionRecord` line."""
        if self._closed:
            raise ValueError("I/O operation on closed EventWriter.")
        if not isinstance(record, (EventRecord, ExtensionRecord)):
            raise TypeError(
                f"EventWriter only accepts EventRecord or ExtensionRecord, "
                f"got {type(record).__name__}"
            )
        if isinstance(record, EventRecord):
            if record.event.session is not None:
                if not record.session_id:
                    raise ValueError(
                        "Session-scoped EventRecord (with event.session set) requires a "
                        "non-empty 'session_id'."
                    )
                if record.trajectory_id is not None:
                    raise ValueError(
                        "Session-scoped EventRecord (with event.session set) must omit "
                        "'trajectory_id'."
                    )
            elif not record.trajectory_id:
                raise ValueError(
                    "Trajectory-scoped EventRecord requires a non-empty 'trajectory_id'."
                )
        out_record: EventRecord | ExtensionRecord = record
        if self._auto_seq and isinstance(record, EventRecord):
            if record.event.seq is None:
                self._seq += 1
                out_record = record.model_copy(
                    update={"event": record.event.model_copy(update={"seq": self._seq})}
                )
            else:
                self._seq = max(self._seq, record.event.seq)

        self._write_raw(dump_record(out_record) + b"\n")
        self.flush()

    def flush(self) -> None:
        """Flush buffered output to the underlying stream."""
        if self._closed:
            raise ValueError("I/O operation on closed EventWriter.")
        if self._text_dest is not None:
            self._text_dest.flush()
        elif self._bin_dest is not None:
            self._bin_dest.flush()
            if self._owned_raw is not None and self._bin_dest is not self._owned_raw:
                self._owned_raw.flush()

    def close(self) -> None:
        """Finalize compression (if enabled) and close any file opened by this writer."""
        if self._closed:
            return
        self._closed = True
        self._stack.close()

    def __enter__(self) -> EventWriter:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def load(
    source: Source,
    *,
    format: FormatKind | None = None,
    unknown: UnknownPolicy = "skip",
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument:
    """Load an ATIF v1.x JSON file or ATIF v2.x NDJSON file/stream into memory.

    ``str`` arguments are always treated as filesystem paths (use :func:`loads` for raw JSON).
    Loaded v2 documents store their source :class:`~pathlib.Path` in the private ``_origin``
    attribute when loaded from a path, preserve original ``meta.schema_version``, envelope
    extras, per-step ``session_id`` presence, and interleaved record encounter order.
    """
    _validate_unknown_policy(unknown)
    with _open_source(source, restore_seekable=False) as (raw_reader, origin):
        unwrapped, compression = _unwrap_compression(raw_reader, limits)
        if format is None:
            detected, stream = _detect_from_reader(unwrapped, compression, limits)
            kind = detected.kind
        else:
            kind = format
            stream = unwrapped

        if kind == "v1_trajectory":
            from atif.v1.trajectory import Trajectory as V1TrajectoryCls

            try:
                raw_doc = _read_bounded_all(stream, limits)
            except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
                raise AtifDecodeError(f"Truncated or corrupt gzip stream: {exc}", line=1) from exc
            if raw_doc.startswith(_UTF8_BOM):
                raw_doc = raw_doc[len(_UTF8_BOM) :]
                _emit(
                    on_finding,
                    Finding(
                        rule_id="reader-stripped-bom",
                        severity=Severity.INFO,
                        message="Stripped leading UTF-8 BOM on line 1.",
                        line=1,
                    ),
                )
            # Keep raising pydantic.ValidationError directly on the v1 path for Harbor compat.
            return V1TrajectoryCls.model_validate_json(raw_doc)

        late_meta_rec: MetaRecord | None = None

        def _capture_late_meta(rec: MetaRecord) -> None:
            nonlocal late_meta_rec
            if late_meta_rec is None:
                late_meta_rec = rec

        records = _iter_v2_records_from_reader(
            stream,
            kind=kind,
            unknown=unknown,
            on_finding=on_finding,
            limits=limits,
            on_late_meta=_capture_late_meta if kind == "v2_events" else None,
        )

        if kind == "v2_events":
            meta: DocumentMeta | None = None
            meta_extra: dict[str, Any] = {}
            events: list[EventRecord] = []
            extensions: list[ExtensionRecord] = []
            unknown_records: list[UnknownRecord] = []
            record_order: list[tuple[Literal["event", "extension", "unknown"], Any]] = []
            saw_any = False
            for record in records:
                saw_any = True
                if isinstance(record, MetaRecord):
                    meta = record.meta
                    meta_extra = dict(record.model_extra) if record.model_extra else {}
                elif isinstance(record, EventRecord):
                    events.append(record)
                    record_order.append(("event", record))
                elif isinstance(record, ExtensionRecord):
                    extensions.append(record)
                    record_order.append(("extension", record))
                elif isinstance(record, UnknownRecord):
                    unknown_records.append(record)
                    record_order.append(("unknown", record))
                else:
                    raise AtifDecodeError(
                        f"Record type {record.type!r} is not allowed in ATIF v2 'events' documents."
                    )
            if not saw_any:
                raise AtifDecodeError("Empty ATIF v2 'events' document.", line=1)
            if meta is None:
                if late_meta_rec is not None:
                    meta = late_meta_rec.meta
                    meta_extra = (
                        dict(late_meta_rec.model_extra) if late_meta_rec.model_extra else {}
                    )
                else:
                    meta = DocumentMeta(schema_version="ATIF-v2.0", document_type="events")
            doc = AtifEventsDocument(
                meta=meta,
                events=events,
                extensions=extensions,
                unknown_records=unknown_records,
            )
            doc._origin = origin
            doc._meta_extra = meta_extra
            doc._record_order = record_order
            return doc

        # kind == "v2_trajectories"
        traj_meta: DocumentMeta | None = None
        traj_meta_extra: dict[str, Any] = {}
        sessions: list[SessionRecord] = []
        trajectories: list[TrajectoryWithSteps] = []
        by_id: dict[str, TrajectoryWithSteps] = {}
        traj_extensions: list[ExtensionRecord] = []
        traj_unknown: list[UnknownRecord] = []
        traj_order: list[
            tuple[Literal["session", "trajectory", "step", "extension", "unknown"], Any]
        ] = []

        for record in records:
            if isinstance(record, MetaRecord):
                traj_meta = record.meta
                traj_meta_extra = dict(record.model_extra) if record.model_extra else {}
            elif isinstance(record, SessionRecord):
                sessions.append(record)
                traj_order.append(("session", record))
            elif isinstance(record, TrajectoryRecord):
                if record.trajectory_id in by_id:
                    raise AtifDecodeError(
                        f"Duplicate trajectory_id {record.trajectory_id!r} in trajectories "
                        "document."
                    )
                bundle = TrajectoryWithSteps(
                    session_id=record.session_id,
                    trajectory_id=record.trajectory_id,
                    trajectory=record.trajectory,
                )
                if record.model_extra:
                    bundle._record_extra = dict(record.model_extra)
                trajectories.append(bundle)
                by_id[record.trajectory_id] = bundle
                traj_order.append(("trajectory", bundle))
            elif isinstance(record, StepRecord):
                owner = by_id.get(record.trajectory_id)
                if owner is None:
                    raise AtifDecodeError(
                        f"StepRecord for trajectory_id {record.trajectory_id!r} appeared before "
                        "its TrajectoryRecord."
                    )
                owner.steps.append(record.step)
                owner._register_step_envelope(
                    record.step,
                    session_id=record.session_id,
                    extra=record.model_extra,
                )
                traj_order.append(("step", (owner, record.step)))
            elif isinstance(record, ExtensionRecord):
                traj_extensions.append(record)
                traj_order.append(("extension", record))
            elif isinstance(record, UnknownRecord):
                traj_unknown.append(record)
                traj_order.append(("unknown", record))
            else:
                raise AtifDecodeError(
                    f"Record type {record.type!r} is not allowed in ATIF v2 "
                    "'trajectories' documents."
                )

        if traj_meta is None:
            raise AtifDecodeError(
                "ATIF v2 'trajectories' document is missing required line-1 'meta' record.",
                line=1,
            )
        traj_doc = AtifTrajectoriesDocument(
            meta=traj_meta,
            sessions=sessions,
            trajectories=trajectories,
            extensions=traj_extensions,
            unknown_records=traj_unknown,
        )
        traj_doc._origin = origin
        traj_doc._meta_extra = traj_meta_extra
        traj_doc._record_order = traj_order
        return traj_doc


def loads(
    data: bytes | str,
    *,
    format: FormatKind | None = None,
    unknown: UnknownPolicy = "skip",
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument:
    """Load an ATIF v1.x or v2.x document from raw ``bytes`` or ``str``."""
    raw = _encode_text_preserving_surrogates(data) if isinstance(data, str) else data
    return load(
        io.BytesIO(raw),
        format=format,
        unknown=unknown,
        on_finding=on_finding,
        limits=limits,
    )


def dump(
    doc: V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument,
    dest: Dest,
    *,
    atomic: bool = True,
    compress: CompressOption = "auto",
) -> None:
    """Serialize an ATIF v1.x or v2.x document to a path or stream.

    Preserves ``doc.meta.schema_version``, envelope extras, per-step ``session_id`` presence,
    and interleaved record order on v2 documents; rejects non-JSON Python objects, non-finite
    floats, and lone surrogates; writes atomically with ``fsync`` and preserved/umask mode for
    filesystem paths; and writes deterministic gzip headers (``mtime=0``, ``filename=""``).
    """
    if isinstance(doc, (AtifEventsDocument, AtifTrajectoriesDocument)):
        write_records(doc.to_records(), dest, atomic=atomic, compress=compress)
        return

    from atif.v1.trajectory import Trajectory as V1TrajectoryCls
    from atif.v1.utils import format_trajectory_json

    if isinstance(doc, V1TrajectoryCls):
        payload = doc.to_json_dict()
        assert_json_serializable(payload)
        encoded = (format_trajectory_json(payload) + "\n").encode("utf-8")
        with _open_dest_writer(dest, atomic=atomic, compress=compress) as (write_fn, flush_fn):
            write_fn(encoded)
            flush_fn()
        return

    raise TypeError(f"Unsupported ATIF document type: {type(doc).__name__}")


def dumps(doc: V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument) -> bytes:
    """Serialize an ATIF v1.x or v2.x document to UTF-8 ``bytes``.

    Note:
        Lines are serialized verbatim without automatic truncation (inline truncation and
        blob externalization are deferred to Wave 2). If a serialized record exceeds the
        default 16 MiB :attr:`ReadLimits.max_line_bytes` reader floor, pass a matching
        elevated ``ReadLimits(max_line_bytes=...)`` to :func:`loads`, :func:`load`,
        :func:`iter_records`, and validation functions when reading the payload back.
    """
    buf = io.BytesIO()
    dump(doc, buf, atomic=False, compress="none")
    return buf.getvalue()


__all__ = [
    "DEFAULT_LIMITS",
    "DEFAULT_MAX_DOCUMENT_BYTES",
    "DEFAULT_MAX_LINE_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "CompressOption",
    "CompressionKind",
    "DetectedFormat",
    "EventWriter",
    "EventWriterMode",
    "FindingCallback",
    "FormatKind",
    "ReadLimits",
    "UnknownPolicy",
    "detect_format",
    "dump",
    "dump_record",
    "dumps",
    "iter_records",
    "load",
    "loads",
    "parse_record",
    "write_records",
]

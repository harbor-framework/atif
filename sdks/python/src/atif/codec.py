"""Format detection, streaming NDJSON/gzip I/O, sans-IO record codecs, and ``EventWriter``."""

from __future__ import annotations

import gzip
import io
import json
import os
import stat
import sys
import tempfile
import zlib
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, NoReturn, TextIO, cast

from atif._json_utils import (
    KNOWN_RECORD_TYPES,
    SURROGATE_RE,
    V2_SCHEMA_VERSION_RE,
    assert_json_serializable,
    coerce_wire_int,
    prepare_raw_json,
    ts_key,
)
from atif._optional import require_pydantic
from atif.errors import (
    AtifDecodeError,
    LimitExceededError,
    UnsupportedFormatError,
    UnsupportedVersionError,
)
from atif.findings import Finding, Severity

if TYPE_CHECKING:
    from atif.v1.trajectory import Trajectory as V1Trajectory
    from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument, TrajectoryWithSteps
    from atif.v2.models import DocumentMeta
    from atif.v2.records import (
        AtifRecord,
        EventRecord,
        ExtensionRecord,
        MetaRecord,
        SessionRecord,
        UnknownRecord,
    )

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

    def read1(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        return self._read_chunk(_CHUNK_SIZE if size < 0 else size)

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
                    raw = _read_some(self._inner, _CHUNK_SIZE)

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
                more = _read_some(self._inner, _CHUNK_SIZE)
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


def _prefix_is_json(buf: bytes | bytearray) -> bool:
    """Return ``True`` once ``buf`` unambiguously starts a UTF-8 JSON/NDJSON stream."""
    if b"\x00" in buf:
        return False
    view = bytes(buf)
    if view.startswith(_UTF8_BOM):
        view = view[len(_UTF8_BOM) :]
    view = view.lstrip(b" \t\r\n")
    return view.startswith((b"{", b"["))


def _peek_magic(reader: _ByteReader) -> bytes:
    """Peek up to ``_MAGIC_PEEK_BYTES`` without stalling live pipes on gzip/zstd/JSON."""
    buf = bytearray()
    while len(buf) < _MAGIC_PEEK_BYTES:
        chunk = _read_some(reader, _MAGIC_PEEK_BYTES - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
        if buf.startswith(_GZIP_MAGIC) or buf.startswith(_ZSTD_MAGIC) or _prefix_is_json(buf):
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
                chunk = gz_reader.read1(peek_limit - len(peek_buf))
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
            if _prefix_is_json(peek_buf):
                break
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


def _parse_raw_record_internal(
    raw_bytes: bytes,
    *,
    line: int | None = None,
    on_finding: FindingCallback | None = None,
) -> dict[str, Any]:
    """Decode one UTF-8 NDJSON line into a plain ``dict`` without Pydantic validation."""
    prefix = f"line {line}: " if line is not None else ""
    try:
        text = raw_bytes.decode("utf-8")
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except RecursionError as exc:
        raise AtifDecodeError(
            f"{prefix}Nesting depth limit exceeded while parsing ATIF record: {exc}",
            line=line,
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _JsonSyntaxDecodeError(f"{prefix}Invalid ATIF JSON: {exc}", line=line) from exc
    except ValueError as exc:
        raise AtifDecodeError(f"{prefix}{exc}", line=line) from exc

    if not isinstance(parsed, dict):
        raise AtifDecodeError(
            f"{prefix}Invalid ATIF record: expected JSON object, got {type(parsed).__name__}.",
            line=line,
        )

    _maybe_raise_unsupported_version(parsed)

    if b"\\u" in raw_bytes:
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
            parsed = sanitized

    rec_type = parsed.get("type")
    if not isinstance(rec_type, str) or not rec_type:
        raise AtifDecodeError(
            f"{prefix}Invalid ATIF record: 'type' must be a non-empty string.",
            line=line,
        )
    if rec_type == "meta":
        meta = parsed.get("meta")
        if not isinstance(meta, dict):
            raise AtifDecodeError(
                f"{prefix}Invalid ATIF record: 'meta' record requires a 'meta' object.",
                line=line,
            )
        _check_v2_schema_version(meta.get("schema_version"), line=line)

    return parsed


def _parse_record_internal(
    line_data: bytes | str,
    *,
    line: int | None = None,
    on_finding: FindingCallback | None = None,
) -> AtifRecord:
    from pydantic import ValidationError

    from atif.v2.primitives import assert_finite_freeform
    from atif.v2.records import _RECORD_ADAPTER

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


def _parse_record_mapping(
    data: Mapping[str, Any],
    *,
    line: int | None = None,
    on_finding: FindingCallback | None = None,
) -> AtifRecord:
    """Validate an in-memory ATIF record mapping without a JSON encode/decode round-trip."""
    require_pydantic("atif.codec._parse_record_mapping")
    from pydantic import ValidationError

    from atif.v2.primitives import assert_finite_freeform
    from atif.v2.records import _RECORD_ADAPTER

    if not isinstance(data, Mapping):
        raise TypeError(f"ATIF record must be a Mapping, got {type(data).__name__}")
    prefix = f"line {line}: " if line is not None else ""
    try:
        sanitized, replaced = _sanitize_surrogates(data)
    except RecursionError as exc:
        raise AtifDecodeError(
            f"{prefix}Nesting depth limit exceeded while parsing ATIF record: {exc}",
            line=line,
        ) from exc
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
        record = _RECORD_ADAPTER.validate_python(sanitized, context=_READER_CONTEXT)
    except RecursionError as exc:
        raise AtifDecodeError(
            f"{prefix}Nesting depth limit exceeded while parsing ATIF record: {exc}",
            line=line,
        ) from exc
    except ValidationError as exc:
        _maybe_raise_unsupported_version(sanitized)
        raise AtifDecodeError(f"{prefix}Invalid ATIF record: {exc}", line=line) from exc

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
    require_pydantic("atif.codec.parse_record")
    return _parse_record_internal(line, line=None, on_finding=on_finding)


def dump_record(record: AtifRecord) -> bytes:
    """Serialize one :data:`~atif.v2.records.AtifRecord` to compact UTF-8 JSON (no trailing LF)."""
    require_pydantic("atif.codec.dump_record")
    from atif.v2.primitives import assert_model_json_serializable

    assert_model_json_serializable(record)
    return record.model_dump_json(exclude_none=True).encode("utf-8")


def _dump_raw_record(record: Mapping[str, Any]) -> bytes:
    """Validate and serialize a raw ATIF record mapping to compact UTF-8 JSON (no trailing LF)."""
    if not isinstance(record, Mapping):
        raise TypeError(f"ATIF raw record must be a Mapping, got {type(record).__name__}")
    rec_type = record.get("type")
    if type(rec_type) is not str or not rec_type:
        raise ValueError(f"ATIF raw record 'type' must be a non-empty string, got {rec_type!r}")
    plain = prepare_raw_json(record)
    return json.dumps(plain, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8"
    )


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


def _iter_v2_stream[TRecord](
    reader: _ByteReader,
    *,
    kind: Literal["v2_events", "v2_trajectories"],
    unknown: UnknownPolicy,
    on_finding: FindingCallback | None,
    limits: ReadLimits,
    parse_line: Callable[[bytes, int], TRecord],
    record_type_of: Callable[[TRecord], str],
    meta_fields_of: Callable[[TRecord], tuple[Any, str]],
    on_late_meta: Callable[[TRecord], None] | None = None,
) -> Iterator[TRecord]:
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
            record = parse_line(raw_line, line_no)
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

        rec_type = record_type_of(record)
        if rec_type == "meta":
            doc_type, schema_version = meta_fields_of(record)
            expected_doc_type = "events" if is_events else "trajectories"
            if doc_type != expected_doc_type:
                raise AtifDecodeError(
                    f"line {line_no}: expected meta.document_type {expected_doc_type!r}, "
                    f"got {doc_type!r}",
                    line=line_no,
                )
            if is_events:
                if not seen_meta and not emitted_any:
                    seen_meta = True
                    first_schema_version = schema_version
                    emitted_any = True
                    yield record
                else:
                    if first_schema_version is not None and schema_version != first_schema_version:
                        raise AtifDecodeError(
                            f"line {line_no}: conflicting meta.schema_version "
                            f"{schema_version!r} (expected {first_schema_version!r})",
                            line=line_no,
                        )
                    if not seen_meta:
                        first_schema_version = schema_version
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
                first_schema_version = schema_version
                emitted_any = True
                yield record
        elif rec_type not in KNOWN_RECORD_TYPES:
            if unknown == "skip":
                _emit(
                    on_finding,
                    Finding(
                        rule_id="reader-skipped-unknown-record",
                        severity=Severity.INFO,
                        message=f"Skipped unknown ATIF record type {rec_type!r}.",
                        line=line_no,
                    ),
                )
            elif unknown == "error":
                raise AtifDecodeError(
                    f"line {line_no}: unknown ATIF record type {rec_type!r}",
                    line=line_no,
                )
            else:
                emitted_any = True
                yield record
        else:
            if is_events and not seen_meta and not emitted_any and rec_type == "event":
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


def _iter_v2_records_from_reader(
    reader: _ByteReader,
    *,
    kind: Literal["v2_events", "v2_trajectories"],
    unknown: UnknownPolicy,
    on_finding: FindingCallback | None,
    limits: ReadLimits,
    on_late_meta: Callable[[MetaRecord], None] | None = None,
) -> Iterator[AtifRecord]:
    def _parse(raw_line: bytes, line_no: int) -> AtifRecord:
        return _parse_record_internal(raw_line, line=line_no, on_finding=on_finding)

    def _meta_fields(record: AtifRecord) -> tuple[Any, str]:
        meta_rec = cast("MetaRecord", record)
        return meta_rec.meta.document_type, meta_rec.meta.schema_version

    def _handle_late_meta(record: AtifRecord) -> None:
        if on_late_meta is not None:
            on_late_meta(cast("MetaRecord", record))

    return _iter_v2_stream(
        reader,
        kind=kind,
        unknown=unknown,
        on_finding=on_finding,
        limits=limits,
        parse_line=_parse,
        record_type_of=lambda rec: rec.type,
        meta_fields_of=_meta_fields,
        on_late_meta=_handle_late_meta if on_late_meta is not None else None,
    )


@contextmanager
def _open_v2_stream(
    source: Source,
    *,
    format: FormatKind | None,
    unknown: UnknownPolicy,
    limits: ReadLimits,
    func_name: str,
) -> Generator[tuple[_ByteReader, Literal["v2_events", "v2_trajectories"]]]:
    _validate_unknown_policy(unknown)
    v1_msg = (
        f"{func_name}() only supports ATIF v2 NDJSON streams ('v2_events' or "
        "'v2_trajectories'); use load() for ATIF v1.x JSON documents."
    )
    if format == "v1_trajectory":
        raise UnsupportedFormatError(v1_msg)

    with _open_source(source, restore_seekable=False) as (raw_reader, _):
        unwrapped, compression = _unwrap_compression(raw_reader, limits)
        if format is None:
            detected, stream = _detect_from_reader(unwrapped, compression, limits)
            if detected.kind == "v1_trajectory":
                raise UnsupportedFormatError(v1_msg)
            kind: Literal["v2_events", "v2_trajectories"] = detected.kind
        else:
            kind = format
            stream = unwrapped
        yield stream, kind


def iter_raw_records(
    source: Source,
    *,
    format: FormatKind | None = None,
    unknown: UnknownPolicy = "skip",
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> Iterator[dict[str, Any]]:
    """Stream plain JSON ``dict`` records from an ATIF v2 NDJSON source without Pydantic.

    Applies the same gzip unwrapping, format detection, non-blocking pipe reads,
    :class:`ReadLimits`, RFC 8259 constant rejection, surrogate sanitization, headerless-events
    handling, repeated-``meta`` checks, crash-tolerant tail recovery, and ``unknown`` policy
    (``"skip"``, ``"preserve"``, or ``"error"``) as :func:`iter_records`, without Pydantic
    schema validation or field coercion.
    """
    with _open_v2_stream(
        source, format=format, unknown=unknown, limits=limits, func_name="iter_raw_records"
    ) as (stream, kind):
        yield from _iter_v2_stream(
            stream,
            kind=kind,
            unknown=unknown,
            on_finding=on_finding,
            limits=limits,
            parse_line=lambda raw_line, line_no: _parse_raw_record_internal(
                raw_line, line=line_no, on_finding=on_finding
            ),
            record_type_of=lambda rec: rec["type"],
            meta_fields_of=lambda rec: (
                rec["meta"].get("document_type"),
                rec["meta"]["schema_version"],
            ),
        )


def _iter_records_gen(
    source: Source,
    *,
    format: FormatKind | None,
    unknown: UnknownPolicy,
    on_finding: FindingCallback | None,
    limits: ReadLimits,
) -> Iterator[AtifRecord]:
    with _open_v2_stream(
        source, format=format, unknown=unknown, limits=limits, func_name="iter_records"
    ) as (stream, kind):
        yield from _iter_v2_records_from_reader(
            stream,
            kind=kind,
            unknown=unknown,
            on_finding=on_finding,
            limits=limits,
        )


def iter_records(
    source: Source,
    *,
    format: FormatKind | None = None,
    unknown: UnknownPolicy = "skip",
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> Iterator[AtifRecord]:
    """Stream :data:`~atif.v2.records.AtifRecord` objects from an ATIF v2 NDJSON source."""
    require_pydantic("atif.codec.iter_records")
    return _iter_records_gen(
        source, format=format, unknown=unknown, on_finding=on_finding, limits=limits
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


def write_raw_records(
    records: Iterable[Mapping[str, Any]],
    dest: Dest,
    *,
    atomic: bool = True,
    compress: CompressOption = "auto",
) -> None:
    """Write raw ATIF record mappings as canonical single-line UTF-8 NDJSON without Pydantic.

    Each item must be a :class:`~collections.abc.Mapping` with a non-empty string ``"type"``
    field and strictly JSON-serializable contents (``str`` keys, finite floats, no lone UTF-16
    surrogates). Uses the same atomic write, permission preservation, ``fsync``, and
    deterministic gzip behavior (``filename=""``, ``mtime=0``) as :func:`write_records`.
    """
    with _open_dest_writer(dest, atomic=atomic, compress=compress) as (write_fn, flush_fn):
        for record in records:
            write_fn(_dump_raw_record(record) + b"\n")
        flush_fn()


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
    require_pydantic("atif.codec.write_records")
    with _open_dest_writer(dest, atomic=atomic, compress=compress) as (write_fn, flush_fn):
        for record in records:
            write_fn(dump_record(record) + b"\n")
        flush_fn()


def _stream_already_has_content(stream: BinaryIO | TextIO) -> bool:
    """Return ``True`` when an open stream is non-empty (EOF != 0) or opened in append mode."""
    seekable_fn = getattr(stream, "seekable", None)
    is_seekable = bool(seekable_fn()) if callable(seekable_fn) else False
    if is_seekable:
        try:
            saved_pos = stream.tell()
            end_pos = stream.seek(0, io.SEEK_END)
            stream.seek(saved_pos)
            return end_pos != 0
        except OSError:
            pass
    stream_mode = getattr(stream, "mode", "")
    return isinstance(stream_mode, str) and "a" in stream_mode


def _stream_is_readable_and_seekable(stream: BinaryIO | TextIO) -> bool:
    readable_fn = getattr(stream, "readable", None)
    seekable_fn = getattr(stream, "seekable", None)
    return bool(callable(readable_fn) and readable_fn() and callable(seekable_fn) and seekable_fn())


def _validate_existing_meta_line(
    raw_line: bytes,
    *,
    label: str,
    schema_version: str,
    limits: ReadLimits,
) -> None:
    """Validate line 1 of an existing events stream before appending."""
    line1 = _strip_optional_cr(raw_line)
    if line1.startswith(_UTF8_BOM):
        line1 = line1[len(_UTF8_BOM) :]
    if len(line1) > limits.max_line_bytes:
        raise LimitExceededError(
            f"line 1: existing header exceeds max_line_bytes ({limits.max_line_bytes})"
        )
    parsed = _parse_raw_record_internal(line1, line=1, on_finding=None)
    rec_type = parsed["type"]
    if rec_type != "meta":
        raise AtifDecodeError(
            f"line 1: cannot append to {label}: expected line-1 'meta' record, got {rec_type!r}",
            line=1,
        )
    meta = parsed["meta"]
    doc_type = meta.get("document_type")
    if doc_type != "events":
        raise AtifDecodeError(
            f"line 1: cannot append to {label}: expected meta.document_type 'events', "
            f"got {doc_type!r}",
            line=1,
        )
    found_sv = meta["schema_version"]
    if found_sv != schema_version:
        raise AtifDecodeError(
            f"line 1: cannot append to {label}: conflicting meta.schema_version "
            f"{found_sv!r} (expected {schema_version!r})",
            line=1,
        )


def _inspect_existing_events_reader(
    reader: _ByteReader,
    *,
    label: str,
    schema_version: str,
    scan_max_seq: bool,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> tuple[bool, int | None]:
    """Decode-verify an existing events stream and optionally recover max explicit ``event.seq``.

    Returns ``(has_content, max_seq)``. Raises :class:`AtifDecodeError` on header conflicts or
    corrupt compressed streams, :class:`LimitExceededError` when ``limits`` are exceeded, and
    :class:`ValueError` (advising shard rotation) on truncated streams or missing trailing ``\\n``.
    """
    byte_budget = min(limits.max_document_bytes, limits.max_total_bytes)
    total_bytes = 0
    last_byte: int | None = None
    line_no = 0
    checked_header = False
    max_seq: int | None = None
    buf = bytearray()

    def _consume_line(raw_line: bytes, current_line: int) -> None:
        nonlocal checked_header, max_seq
        if not checked_header:
            _validate_existing_meta_line(
                raw_line,
                label=label,
                schema_version=schema_version,
                limits=limits,
            )
            checked_header = True
            return
        if not scan_max_seq:
            return
        cleaned = _strip_optional_cr(raw_line)
        if len(cleaned) > limits.max_line_bytes:
            raise LimitExceededError(
                f"line {current_line}: line length ({len(cleaned)} bytes) exceeds "
                f"max_line_bytes ({limits.max_line_bytes})"
            )
        if not cleaned.strip():
            return
        rec = _parse_raw_record_internal(cleaned, line=current_line, on_finding=None)
        rec_type = rec["type"]
        if rec_type == "event":
            event = rec.get("event")
            if not isinstance(event, dict):
                raise AtifDecodeError(
                    f"line {current_line}: cannot append to {label}: 'event' record requires "
                    "an 'event' object.",
                    line=current_line,
                )
            raw_seq = event.get("seq")
            if raw_seq is not None:
                parsed_seq = coerce_wire_int(raw_seq, allow_protojson_str=True)
                if type(parsed_seq) is not int:
                    raise AtifDecodeError(
                        f"line {current_line}: cannot append to {label}: invalid event.seq "
                        f"{raw_seq!r}",
                        line=current_line,
                    )
                max_seq = parsed_seq if max_seq is None else max(max_seq, parsed_seq)
        elif rec_type == "meta":
            meta = rec["meta"]
            doc_type = meta.get("document_type")
            found_sv = meta["schema_version"]
            if doc_type != "events" or found_sv != schema_version:
                raise AtifDecodeError(
                    f"line {current_line}: cannot append to {label}: conflicting repeated 'meta' "
                    f"(document_type={doc_type!r}, schema_version={found_sv!r})",
                    line=current_line,
                )

    def _drain_complete_lines() -> None:
        nonlocal line_no
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                break
            line_no += 1
            raw = bytes(buf[:nl_idx])
            del buf[: nl_idx + 1]
            _consume_line(raw, line_no)
            if checked_header and not scan_max_seq:
                buf.clear()
                break

    while True:
        if not checked_header or scan_max_seq:
            _drain_complete_lines()
            if not checked_header or scan_max_seq:
                pending_bom = (
                    len(_UTF8_BOM)
                    if (not checked_header and bytes(buf).startswith(_UTF8_BOM))
                    else 0
                )
                effective_len = len(buf) - pending_bom
                if effective_len > limits.max_line_bytes + 1:
                    raise LimitExceededError(
                        f"line {line_no + 1}: line exceeds max_line_bytes ({limits.max_line_bytes})"
                    )
        else:
            effective_len = 0

        remaining = byte_budget - total_bytes
        try:
            if remaining <= 0:
                probe = reader.read(1)
                if probe:
                    _raise_if_over_budget(total_bytes + len(probe), limits)
                break
            read_cap = min(_CHUNK_SIZE, remaining + 1)
            if not checked_header or scan_max_seq:
                read_cap = min(read_cap, limits.max_line_bytes - effective_len + 3)
            chunk = reader.read(max(1, read_cap))
        except EOFError as exc:
            raise ValueError(
                f"Cannot append to {label}: compressed stream is truncated ({exc}). "
                "Rotate to a fresh event shard per restart (for example "
                "events-002.atif-e.jsonl.gz) instead of appending into a truncated file."
            ) from exc
        except (zlib.error, gzip.BadGzipFile) as exc:
            raise AtifDecodeError(
                f"line {max(1, line_no)}: cannot append to {label}: corrupt gzip stream: {exc}",
                line=max(1, line_no),
            ) from exc

        if not chunk:
            break
        total_bytes += len(chunk)
        _raise_if_over_budget(total_bytes, limits)
        last_byte = chunk[-1]
        if not checked_header or scan_max_seq:
            buf.extend(chunk)

    if total_bytes == 0:
        return False, None

    if not checked_header:
        _validate_existing_meta_line(
            bytes(buf),
            label=label,
            schema_version=schema_version,
            limits=limits,
        )

    if last_byte != ord("\n"):
        raise ValueError(
            f"Cannot append to {label}: file does not end with a newline "
            "(possible crash-truncated tail). Rotate to a fresh event shard per restart "
            "(for example events-002.atif-e.jsonl) instead of appending into a partial line."
        )

    return True, max_seq


def _verify_existing_events_file(
    dest_path: Path,
    *,
    schema_version: str,
    compress_kind: CompressionKind,
    scan_max_seq: bool,
) -> tuple[bool, int | None]:
    """Verify an existing plain or gzip events file is safe to append without duplicating ``meta``.

    Checks line 1 (bounded by ``DEFAULT_LIMITS``) for a compatible ``MetaRecord``
    (``document_type == "events"`` and matching ``schema_version``), verifies the decoded byte
    stream ends cleanly on ``b'\\n'`` so appending never concatenates two JSON objects into one
    line, and when ``scan_max_seq=True`` recovers the maximum explicit integer ``event.seq``.
    """
    if compress_kind == "gzip":
        with dest_path.open("rb") as existing_fh:
            gz_reader = _BoundedGzipReader(cast(_ByteReader, existing_fh))
            return _inspect_existing_events_reader(
                gz_reader,
                label=str(dest_path),
                schema_version=schema_version,
                scan_max_seq=scan_max_seq,
                limits=DEFAULT_LIMITS,
            )

    max_read = DEFAULT_LIMITS.max_line_bytes + len(_UTF8_BOM) + 3
    with dest_path.open("rb") as existing_fh:
        raw_line1 = existing_fh.readline(max_read)
        if not raw_line1:
            return False, None
        has_nl = raw_line1.endswith(b"\n")
        _validate_existing_meta_line(
            raw_line1[:-1] if has_nl else raw_line1,
            label=str(dest_path),
            schema_version=schema_version,
            limits=DEFAULT_LIMITS,
        )
        existing_fh.seek(-1, os.SEEK_END)
        if existing_fh.read(1) != b"\n":
            raise ValueError(
                f"Cannot append to {dest_path}: file does not end with a newline "
                "(possible crash-truncated tail). Rotate to a fresh event shard per restart "
                "(for example events-002.atif-e.jsonl) instead of appending into a partial line."
            )
        if not scan_max_seq:
            return True, None
        existing_fh.seek(0)
        return _inspect_existing_events_reader(
            cast(_ByteReader, existing_fh),
            label=str(dest_path),
            schema_version=schema_version,
            scan_max_seq=True,
            limits=DEFAULT_LIMITS,
        )


class EventWriter:
    """Streaming ATIF v2.0 Event Producer writing line-1 ``meta`` and flushed NDJSON events.

    Runs with zero third-party dependencies (never importing ``pydantic`` when given plain
    ``Mapping`` records) and also accepts typed :class:`~atif.v2.records.EventRecord` and
    :class:`~atif.v2.records.ExtensionRecord` instances when ``atif[pydantic]`` is installed.

    Write modes (``mode``):
        * ``"a"`` (default — safe resume/append): Creates the file and writes line-1 ``meta``
          if the target path does not exist or is empty. On an existing non-empty path (both
          uncompressed ``.jsonl`` and gzip ``.jsonl.gz``), decode-verifies line-1 ``meta``
          compatibility (``document_type == "events"`` and matching ``schema_version``) and
          trailing newline termination (bounded by :data:`DEFAULT_LIMITS`), then appends
          without emitting a duplicate ``meta`` (writing a fresh gzip member for ``.gz``).
          When ``auto_seq=True``, also scans existing records to continue monotonically from
          the maximum explicit ``event.seq``. On a caller-owned readable, seekable stream,
          inspects the entire existing stream from ``0`` through EOF (regardless of initial
          cursor position), verifies header compatibility, trailing newline termination, and
          maximum ``event.seq`` (when ``auto_seq=True``), seeks to EOF before appending without
          emitting a duplicate ``meta`` (leaving an empty stream at ``0`` to write ``meta``),
          and restores the original cursor position without modifying the stream on failure.
          On an unreadable or non-seekable stream that already has content or is opened in
          append mode, skips emitting a duplicate ``meta`` (and requires an explicit
          ``start_seq`` when ``auto_seq=True``).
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
        start_seq: int | None = None,
        extensions: Mapping[str, Mapping[str, Any]] | None = None,
        compress: CompressOption = "auto",
        mode: EventWriterMode = "a",
    ) -> None:
        if mode not in ("a", "w", "x"):
            raise ValueError(f"Invalid EventWriter mode {mode!r}; expected 'a', 'w', or 'x'.")
        if start_seq is not None and (
            isinstance(start_seq, bool) or not isinstance(start_seq, int) or start_seq < 1
        ):
            raise ValueError(f"start_seq must be an integer >= 1, got {start_seq!r}.")
        if type(schema_version) is not str or not V2_SCHEMA_VERSION_RE.match(schema_version):
            raise ValueError(
                f"Unsupported ATIF schema_version {schema_version!r}; expected 'ATIF-v2.<minor>'."
            )
        meta: dict[str, Any] = {
            "schema_version": schema_version,
            "document_type": "events",
        }
        if create_time is not None:
            ts_key(create_time)
            meta["create_time"] = create_time
        if extensions is not None:
            if not isinstance(extensions, Mapping):
                raise ValueError(
                    "extensions must be a mapping of namespace to object, "
                    f"got {type(extensions).__name__}."
                )
            for ns, ext_payload in extensions.items():
                if type(ns) is not str:
                    raise ValueError(f"extensions key must be a str, got {type(ns).__name__}.")
                if not isinstance(ext_payload, Mapping):
                    raise ValueError(
                        f"extensions[{ns!r}] must be a mapping, got {type(ext_payload).__name__}."
                    )
            meta["extensions"] = extensions

        self._auto_seq = auto_seq
        self._seq = 0
        self._closed = False
        self._stack = ExitStack()
        self._owned_raw: BinaryIO | None = None
        self._text_dest: TextIO | None = None
        self._bin_dest: BinaryIO | None = None
        self._gzip_dest: gzip.GzipFile | None = None

        compress_kind = _resolve_compress(dest, compress)
        header_bytes = _dump_raw_record({"type": "meta", "meta": meta}) + b"\n"
        write_header = True
        recovered_max_seq: int | None = None

        def _resolve_initial_seq(recovered: int | None) -> int:
            if start_seq is not None:
                if recovered is not None and start_seq <= recovered:
                    raise ValueError(
                        f"start_seq ({start_seq}) must be greater than existing maximum "
                        f"event.seq ({recovered})."
                    )
                return start_seq - 1
            if recovered is not None:
                return max(0, recovered)
            return 0

        try:
            if isinstance(dest, io.TextIOBase):
                if compress_kind == "gzip":
                    raise ValueError("Cannot write gzip-compressed bytes to a text stream.")
                text_dest = cast(TextIO, dest)
                if mode == "a" and _stream_is_readable_and_seekable(text_dest):
                    saved_pos = text_dest.tell()
                    try:
                        end_pos = text_dest.seek(0, io.SEEK_END)
                        if end_pos != 0:
                            text_dest.seek(0)
                            has_content, recovered_max_seq = _inspect_existing_events_reader(
                                _TextToUtf8Reader(text_dest),
                                label="<text stream>",
                                schema_version=schema_version,
                                scan_max_seq=auto_seq,
                                limits=DEFAULT_LIMITS,
                            )
                            write_header = not has_content
                            self._seq = _resolve_initial_seq(recovered_max_seq)
                            text_dest.seek(0, io.SEEK_END)
                        else:
                            self._seq = _resolve_initial_seq(None)
                    except BaseException:
                        text_dest.seek(saved_pos)
                        raise
                else:
                    if mode == "a" and _stream_already_has_content(text_dest):
                        if auto_seq and start_seq is None:
                            raise ValueError(
                                "Cannot resume EventWriter(..., auto_seq=True) on an unreadable "
                                "or non-seekable append stream without an explicit start_seq. "
                                "Pass start_seq=<next_seq> or rotate to a fresh event shard."
                            )
                        write_header = False
                    self._seq = _resolve_initial_seq(recovered_max_seq)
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
                        has_content, recovered_max_seq = _verify_existing_events_file(
                            dest_path,
                            schema_version=schema_version,
                            compress_kind=compress_kind,
                            scan_max_seq=auto_seq,
                        )
                        write_header = not has_content
                    open_mode = "ab"
                self._seq = _resolve_initial_seq(recovered_max_seq)
                raw_fh = self._stack.enter_context(dest_path.open(open_mode))  # noqa: SIM115
                self._owned_raw = raw_fh
                if compress_kind == "gzip":
                    gz = self._stack.enter_context(
                        gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0)
                    )
                    self._gzip_dest = gz
                    self._bin_dest = cast(BinaryIO, gz)
                else:
                    self._bin_dest = raw_fh
            else:
                bin_fh = cast(BinaryIO, dest)
                if mode == "a" and _stream_is_readable_and_seekable(bin_fh):
                    saved_pos = bin_fh.tell()
                    try:
                        end_pos = bin_fh.seek(0, io.SEEK_END)
                        if end_pos != 0:
                            bin_fh.seek(0)
                            existing_reader: _ByteReader = cast(_ByteReader, bin_fh)
                            if compress_kind == "gzip":
                                existing_reader = _BoundedGzipReader(existing_reader)
                            has_content, recovered_max_seq = _inspect_existing_events_reader(
                                existing_reader,
                                label="<binary stream>",
                                schema_version=schema_version,
                                scan_max_seq=auto_seq,
                                limits=DEFAULT_LIMITS,
                            )
                            write_header = not has_content
                            self._seq = _resolve_initial_seq(recovered_max_seq)
                            bin_fh.seek(0, io.SEEK_END)
                        else:
                            self._seq = _resolve_initial_seq(None)
                    except BaseException:
                        bin_fh.seek(saved_pos)
                        raise
                else:
                    if mode == "a" and _stream_already_has_content(bin_fh):
                        if auto_seq and start_seq is None:
                            raise ValueError(
                                "Cannot resume EventWriter(..., auto_seq=True) on an unreadable "
                                "or non-seekable append stream without an explicit start_seq. "
                                "Pass start_seq=<next_seq> or rotate to a fresh event shard."
                            )
                        write_header = False
                    self._seq = _resolve_initial_seq(recovered_max_seq)
                if compress_kind == "gzip":
                    gz = self._stack.enter_context(
                        gzip.GzipFile(filename="", mode="wb", fileobj=bin_fh, mtime=0)
                    )
                    self._gzip_dest = gz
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

    def write(self, record: EventRecord | ExtensionRecord | Mapping[str, Any]) -> None:
        """Write and flush one ``event`` or ``extension`` record (typed model or ``Mapping``)."""
        if self._closed:
            raise ValueError("I/O operation on closed EventWriter.")
        if isinstance(record, Mapping):
            rec_type = record.get("type")
            next_seq = self._seq
            out_mapping: Mapping[str, Any] = record
            if rec_type == "event":
                event = record.get("event")
                if not isinstance(event, Mapping):
                    raise ValueError("EventWriter 'event' record requires an 'event' mapping.")
                session_id = record.get("session_id")
                trajectory_id = record.get("trajectory_id")
                if event.get("session") is not None:
                    if type(session_id) is not str or not session_id:
                        raise ValueError(
                            "Session-scoped event record (with event.session set) requires a "
                            "non-empty 'session_id'."
                        )
                    if trajectory_id is not None:
                        raise ValueError(
                            "Session-scoped event record (with event.session set) must omit "
                            "'trajectory_id'."
                        )
                else:
                    if type(trajectory_id) is not str or not trajectory_id:
                        raise ValueError(
                            "Trajectory-scoped event record requires a non-empty 'trajectory_id'."
                        )
                    if session_id is not None and type(session_id) is not str:
                        raise ValueError("Event record 'session_id' must be a string when set.")
                seq = event.get("seq")
                if seq is not None and type(seq) is not int:
                    raise ValueError(f"Event 'seq' must be an integer, got {type(seq).__name__}.")
                if self._auto_seq:
                    if seq is None:
                        next_seq = self._seq + 1
                        out_event = dict(event)
                        out_event["seq"] = next_seq
                        out_dict = dict(record)
                        out_dict["event"] = out_event
                        out_mapping = out_dict
                    else:
                        next_seq = max(self._seq, seq)
            elif rec_type == "extension":
                if not isinstance(record.get("extension"), Mapping):
                    raise ValueError(
                        "EventWriter 'extension' record requires an 'extension' mapping."
                    )
            else:
                raise ValueError(
                    "EventWriter mapping record 'type' must be 'event' or 'extension', "
                    f"got {rec_type!r}."
                )
            payload = _dump_raw_record(out_mapping) + b"\n"
            self._write_raw(payload)
            self.flush()
            self._seq = next_seq
            return

        records_mod = sys.modules.get("atif.v2.records")
        event_cls = getattr(records_mod, "EventRecord", None)
        ext_cls = getattr(records_mod, "ExtensionRecord", None)
        if event_cls is None or ext_cls is None or not isinstance(record, (event_cls, ext_cls)):
            raise TypeError(
                "EventWriter only accepts EventRecord, ExtensionRecord, or Mapping, "
                f"got {type(record).__name__}"
            )
        next_seq = self._seq
        out_record: EventRecord | ExtensionRecord = cast("EventRecord | ExtensionRecord", record)
        if isinstance(record, event_cls):
            ev_record = cast("EventRecord", record)
            if ev_record.event.session is not None:
                if not ev_record.session_id:
                    raise ValueError(
                        "Session-scoped EventRecord (with event.session set) requires a "
                        "non-empty 'session_id'."
                    )
                if ev_record.trajectory_id is not None:
                    raise ValueError(
                        "Session-scoped EventRecord (with event.session set) must omit "
                        "'trajectory_id'."
                    )
            elif not ev_record.trajectory_id:
                raise ValueError(
                    "Trajectory-scoped EventRecord requires a non-empty 'trajectory_id'."
                )
            if self._auto_seq:
                if ev_record.event.seq is None:
                    next_seq = self._seq + 1
                    out_record = ev_record.model_copy(
                        update={"event": ev_record.event.model_copy(update={"seq": next_seq})}
                    )
                else:
                    next_seq = max(self._seq, ev_record.event.seq)

        payload = dump_record(out_record) + b"\n"
        self._write_raw(payload)
        self.flush()
        self._seq = next_seq

    def flush(self) -> None:
        """Flush buffered output (including gzip sync-flush) to the underlying stream."""
        if self._closed:
            raise ValueError("I/O operation on closed EventWriter.")
        if self._text_dest is not None:
            self._text_dest.flush()
        elif self._gzip_dest is not None:
            self._gzip_dest.flush(zlib.Z_SYNC_FLUSH)
            if self._owned_raw is not None:
                self._owned_raw.flush()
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
    require_pydantic("atif.codec.load")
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

        from atif.v2.documents import (
            AtifEventsDocument,
            AtifTrajectoriesDocument,
            TrajectoryWithSteps,
        )
        from atif.v2.models import DocumentMeta
        from atif.v2.records import (
            EventRecord,
            ExtensionRecord,
            MetaRecord,
            SessionRecord,
            StepRecord,
            TrajectoryRecord,
            UnknownRecord,
        )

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


def load_trajectories(
    source: Source,
    *,
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> AtifTrajectoriesDocument:
    """Load any ATIF v1.x or v2.x file or stream as a consolidated ``AtifTrajectoriesDocument``.

    Detects and reads ``source`` via :func:`load`:
    - :class:`~atif.v2.documents.AtifTrajectoriesDocument` is returned directly.
    - :class:`~atif.v2.documents.AtifEventsDocument` is consolidated via
      :func:`atif.consolidation.consolidate`.
    - :class:`~atif.v1.Trajectory` is upgraded via :func:`atif.migration.upgrade_v1`
      using default options (imported lazily so loading ATIF v2 inputs never imports
      ``atif.v1``). Call :func:`load` followed by
      ``upgrade_v1(traj, trajectory_id=..., parent_trajectory_id=..., resolver=..., ...)``
      when custom migration options (such as ``media_root``, ``normalizer``, or ``on_finding``)
      are required.
    """
    require_pydantic("atif.codec.load_trajectories")
    loaded = load(source, on_finding=on_finding, limits=limits)
    from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument

    if isinstance(loaded, AtifTrajectoriesDocument):
        return loaded
    if isinstance(loaded, AtifEventsDocument):
        from atif.consolidation import consolidate

        doc = consolidate(loaded, on_finding=on_finding)
        doc._origin = loaded._origin
        return doc
    from atif.migration import upgrade_v1

    upgraded = upgrade_v1(loaded, on_finding=on_finding)
    upgraded._origin = Path(source) if isinstance(source, (str, Path)) else None
    return upgraded


def loads(
    data: bytes | str,
    *,
    format: FormatKind | None = None,
    unknown: UnknownPolicy = "skip",
    on_finding: FindingCallback | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument:
    """Load an ATIF v1.x or v2.x document from raw ``bytes`` or ``str``."""
    require_pydantic("atif.codec.loads")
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
    require_pydantic("atif.codec.dump")
    from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument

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
    require_pydantic("atif.codec.dumps")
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
    "iter_raw_records",
    "iter_records",
    "load",
    "load_trajectories",
    "loads",
    "parse_record",
    "write_raw_records",
    "write_records",
]

import { AtifDecodeError, LimitExceededError, UnsupportedFormatError } from "./errors.ts";
import { Gunzip, GzipError } from "./gunzip.ts";

/** A string, or bytes. A Node file stream is an async iterable of bytes. */
export type Source = string | Uint8Array | ReadableStream<Uint8Array> | AsyncIterable<Uint8Array>;

export type Compression = "none" | "gzip";

/** The limits apply to the bytes after decompression. */
export interface ReadLimits {
  /** The default is 16 MiB, the minimum that the specification requires. */
  maxLineBytes?: number;
  /** The default is 512 MiB. */
  maxDocumentBytes?: number;
}

export interface Line {
  /** From 1. Empty lines count. */
  number: number;
  /** Without the line ending and without a byte order mark. */
  bytes: Uint8Array;
  /** False for a last line that has no line ending. */
  isTerminated: boolean;
}

/** The gzip stream stops before its end. */
export class TruncatedGzipError extends AtifDecodeError {}

const MIB = 1024 * 1024;
const LF = 0x0a;
const CR = 0x0d;
const GZIP_MAGIC = [0x1f, 0x8b];
const ZSTD_MAGIC = [0x28, 0xb5, 0x2f, 0xfd];
const BYTE_ORDER_MARK = [0xef, 0xbb, 0xbf];

/** Splits the bytes on LF. It yields each line as soon as its LF is there, and skips empty lines. */
export async function* splitLines(
  chunks: AsyncIterable<Uint8Array>,
  limits: ReadLimits = {},
  onByteOrderMark: () => void = () => {},
): AsyncGenerator<Line, void, undefined> {
  const maxLineBytes = checkLimit("maxLineBytes", limits.maxLineBytes ?? 16 * MIB);
  const maxDocumentBytes = checkLimit("maxDocumentBytes", limits.maxDocumentBytes ?? 512 * MIB);
  let number = 1;
  let documentBytes = 0;
  // The start of the current line. A chunk can be very small, so do not keep a list of the chunks.
  let buffer: Uint8Array = new Uint8Array(0);
  let length = 0;

  const addPart = (part: Uint8Array) => {
    documentBytes += part.length;
    if (documentBytes > maxDocumentBytes) {
      throw new LimitExceededError(`line ${number}: document over ${maxDocumentBytes} bytes`);
    }
    // Stop before the end of a long line. The byte order mark and the CR do not count.
    checkLineLength(length + part.length - BYTE_ORDER_MARK.length - 1);
    if (length === 0) {
      // Most lines are in one chunk: do not copy them.
      buffer = part;
    } else {
      if (length + part.length > buffer.length) {
        const larger = new Uint8Array(Math.max(2 * length, length + part.length));
        larger.set(buffer.subarray(0, length));
        buffer = larger;
      }
      buffer.set(part, length);
    }
    length += part.length;
  };
  const checkLineLength = (size: number) => {
    if (size > maxLineBytes) {
      throw new LimitExceededError(`line ${number}: line over ${maxLineBytes} bytes`);
    }
  };
  const takeLine = (isTerminated: boolean): Line => {
    let bytes = buffer.subarray(0, length);
    buffer = new Uint8Array(0);
    length = 0;
    if (bytes.at(-1) === CR) bytes = bytes.subarray(0, -1);
    if (number === 1 && startsWith(bytes, BYTE_ORDER_MARK)) {
      bytes = bytes.subarray(BYTE_ORDER_MARK.length);
      onByteOrderMark();
    }
    checkLineLength(bytes.length);
    return { number: number++, bytes, isTerminated };
  };

  try {
    for await (const chunk of chunks) {
      let start = 0;
      for (let end = chunk.indexOf(LF); end !== -1; end = chunk.indexOf(LF, start)) {
        addPart(chunk.subarray(start, end));
        documentBytes++;
        start = end + 1;
        const line = takeLine(true);
        if (!isEmpty(line)) yield line;
      }
      if (start < chunk.length) addPart(chunk.subarray(start));
    }
  } catch (error) {
    if (!(error instanceof GzipError)) throw error;
    const ErrorClass = error instanceof CutGzipError ? TruncatedGzipError : AtifDecodeError;
    throw new ErrorClass(`invalid gzip data: ${error.message}`, number, { cause: error });
  }
  if (length > 0) {
    const line = takeLine(false);
    if (!isEmpty(line)) yield line;
  }
}

/** Reads the source. The end of the generator releases the source, also after an early stop. */
export async function* readBytes(source: Source): AsyncGenerator<Uint8Array, void, undefined> {
  if (typeof source === "string") {
    // TextEncoder replaces a lone surrogate without a report. As an escape, the reader reports it.
    yield new TextEncoder().encode(source.replace(/\p{Surrogate}/gu, escapeSurrogate));
  } else if (source instanceof Uint8Array) {
    yield source;
  } else if ("getReader" in source) {
    // Not all browsers can iterate over a ReadableStream.
    const reader = source.getReader();
    try {
      for (let next = await reader.read(); !next.done; next = await reader.read()) {
        yield checkChunk(next.value);
      }
    } finally {
      // Do not wait: for a branch of tee(), this promise can stay open for ever.
      reader.cancel().catch(() => {});
    }
  } else {
    for await (const chunk of source) yield checkChunk(chunk);
  }
}

/** Finds the compression by the first bytes. */
export async function decompress(
  chunks: AsyncGenerator<Uint8Array, void, undefined>,
): Promise<{ compression: Compression; chunks: AsyncIterable<Uint8Array> }> {
  let head: Uint8Array = new Uint8Array(0);
  while (isPrefixOf(head, GZIP_MAGIC) || isPrefixOf(head, ZSTD_MAGIC)) {
    const next = await chunks.next();
    if (next.done) break;
    head = concat([head, next.value], head.length + next.value.length);
  }
  if (startsWith(head, ZSTD_MAGIC)) {
    throw new UnsupportedFormatError(
      "Zstandard files are not supported: decompress the file first",
    );
  }
  const all = prepend(head, chunks);
  return startsWith(head, GZIP_MAGIC)
    ? { compression: "gzip", chunks: gunzip(all) }
    : { compression: "none", chunks: all };
}

export function concat(parts: Uint8Array[], length: number): Uint8Array {
  if (parts.length === 1) return parts[0] as Uint8Array;
  const all = new Uint8Array(length);
  let offset = 0;
  for (const part of parts) {
    all.set(part, offset);
    offset += part.length;
  }
  return all;
}

class CutGzipError extends GzipError {}

async function* gunzip(chunks: AsyncIterable<Uint8Array>): AsyncGenerator<Uint8Array> {
  const decoder = new Gunzip();
  for await (const chunk of chunks) {
    decoder.push(chunk);
    for (let out = decoder.read(); out !== undefined; out = decoder.read()) yield out;
  }
  if (!decoder.isComplete) throw new CutGzipError("the data is cut");
}

async function* prepend(
  head: Uint8Array,
  chunks: AsyncIterable<Uint8Array>,
): AsyncGenerator<Uint8Array> {
  if (head.length > 0) yield head;
  yield* chunks;
}

function checkLimit(name: string, value: number): number {
  if (!(value > 0)) throw new RangeError(`${name} must be more than 0, got ${value}`);
  return value;
}

function checkChunk(chunk: unknown): Uint8Array {
  if (chunk instanceof Uint8Array) return chunk;
  throw new TypeError(`The source must give Uint8Array chunks, got ${typeof chunk}`);
}

function escapeSurrogate(surrogate: string): string {
  return `\\u${surrogate.charCodeAt(0).toString(16)}`;
}

function isEmpty(line: Line): boolean {
  return line.bytes.every((byte) => byte === 0x20 || byte === 0x09 || byte === CR);
}

function startsWith(bytes: Uint8Array, prefix: number[]): boolean {
  return prefix.every((byte, index) => bytes[index] === byte);
}

function isPrefixOf(bytes: Uint8Array, whole: number[]): boolean {
  return bytes.length < whole.length && bytes.every((byte, index) => whole[index] === byte);
}

import { AtifDecodeError, LimitExceededError, UnsupportedFormatError } from "./errors.ts";
import { CutGzipError, Gunzip, GzipError } from "./gunzip.ts";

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
): AsyncGenerator<Line> {
  const maxLineBytes = checkLimit("maxLineBytes", limits.maxLineBytes ?? 16 * MIB);
  const maxDocumentBytes = checkLimit("maxDocumentBytes", limits.maxDocumentBytes ?? 512 * MIB);
  const buffer = new ByteBuffer();
  let number = 1;
  let documentBytes = 0;

  const addPart = (part: Uint8Array) => {
    documentBytes += part.length;
    if (documentBytes > maxDocumentBytes) {
      throw new LimitExceededError(`line ${number}: document over ${maxDocumentBytes} bytes`);
    }
    // Stop before the end of a long line. The byte order mark, the CR and the LF do not count.
    checkLineLength(buffer.length + part.length - BYTE_ORDER_MARK.length - 2);
    buffer.append(part);
  };
  const checkLineLength = (length: number) => {
    if (length > maxLineBytes) {
      throw new LimitExceededError(`line ${number}: line over ${maxLineBytes} bytes`);
    }
  };
  const takeLine = (): Line => {
    let bytes = buffer.take();
    const isTerminated = bytes.at(-1) === LF;
    if (isTerminated) bytes = bytes.subarray(0, -1);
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
      for (let start = 0, end = 0; start < chunk.length; start = end) {
        end = chunk.indexOf(LF, start) + 1 || chunk.length;
        addPart(chunk.subarray(start, end));
        if (chunk[end - 1] !== LF) break;
        const line = takeLine();
        if (!isEmpty(line)) yield line;
      }
    }
  } catch (error) {
    if (!(error instanceof GzipError)) throw error;
    throw new AtifDecodeError(`invalid gzip data: ${error.message}`, number, { cause: error });
  }
  const line = takeLine();
  if (!isEmpty(line)) yield line;
}

/** Reads the source. The end of the generator releases the source, also after an early stop. */
export async function* readBytes(source: Source): AsyncGenerator<Uint8Array, void, undefined> {
  if (typeof source === "string") {
    // TextEncoder replaces a lone surrogate without a report. As an escape, the reader reports it.
    yield new TextEncoder().encode(source.replace(/\p{Surrogate}/gu, escapeSurrogate));
  } else if (source instanceof Uint8Array) {
    yield source;
  } else {
    for await (const chunk of "getReader" in source ? readStream(source) : source) {
      if (!(chunk instanceof Uint8Array)) {
        throw new TypeError(`The source must give Uint8Array chunks, got ${typeof chunk}`);
      }
      // The source can use its buffer again, and an open line waits for the next chunk. The method
      // slice of a Node.js Buffer does not copy. The copy stays a Buffer, which finds a LF faster.
      yield Uint8Array.prototype.slice.call(chunk);
    }
  }
}

/** Finds the compression by the first bytes. */
export async function decompress(
  chunks: AsyncGenerator<Uint8Array>,
): Promise<{ compression: Compression; chunks: AsyncIterable<Uint8Array> }> {
  const head: Uint8Array[] = [];
  const magic: number[] = [];
  while (magic.length < ZSTD_MAGIC.length) {
    const next = await chunks.next();
    if (next.done) break;
    head.push(next.value);
    magic.push(...next.value.subarray(0, ZSTD_MAGIC.length));
  }
  if (startsWith(magic, ZSTD_MAGIC)) {
    throw new UnsupportedFormatError(
      "Zstandard files are not supported: decompress the file first",
    );
  }
  const all = prepend(head, chunks);
  return startsWith(magic, GZIP_MAGIC)
    ? { compression: "gzip", chunks: gunzip(all) }
    : { compression: "none", chunks: all };
}

/** Bytes that grow. The parts can be very small, so it does not keep a list of them. */
export class ByteBuffer {
  #bytes: Uint8Array = new Uint8Array(0);
  length = 0;

  append(part: Uint8Array): void {
    const length = this.length + part.length;
    if (this.length === 0) {
      // Most lines are in one chunk: do not copy them.
      this.#bytes = part;
    } else {
      if (length > this.#bytes.length) {
        const larger = new Uint8Array(Math.max(2 * this.length, length));
        larger.set(this.#bytes.subarray(0, this.length));
        this.#bytes = larger;
      }
      this.#bytes.set(part, this.length);
    }
    this.length = length;
  }

  /** Returns all bytes and starts again with none. */
  take(): Uint8Array {
    const bytes = this.#bytes.subarray(0, this.length);
    this.length = 0;
    return bytes;
  }
}

/** Not all browsers can iterate over a ReadableStream. */
async function* readStream(stream: ReadableStream<Uint8Array>): AsyncGenerator<Uint8Array> {
  const reader = stream.getReader();
  try {
    for (let next = await reader.read(); !next.done; next = await reader.read()) yield next.value;
  } finally {
    // Do not wait: for a branch of tee(), this promise can stay open for ever.
    reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function* gunzip(chunks: AsyncIterable<Uint8Array>): AsyncGenerator<Uint8Array> {
  const decoder = new Gunzip();
  for await (const chunk of chunks) {
    decoder.push(chunk);
    for (let out = decoder.read(); out !== undefined; out = decoder.read()) yield out;
  }
  if (!decoder.isComplete) throw new CutGzipError("the data is cut");
}

async function* prepend(
  head: Uint8Array[],
  rest: AsyncIterable<Uint8Array>,
): AsyncGenerator<Uint8Array> {
  yield* head;
  yield* rest;
}

function checkLimit(name: string, value: number): number {
  if (!(value > 0)) throw new RangeError(`${name} must be more than 0, got ${value}`);
  return value;
}

function escapeSurrogate(surrogate: string): string {
  return `\\u${surrogate.charCodeAt(0).toString(16)}`;
}

function isEmpty(line: Line): boolean {
  return line.bytes.every((byte) => byte === 0x20 || byte === 0x09 || byte === CR);
}

function startsWith(bytes: ArrayLike<number>, prefix: number[]): boolean {
  return prefix.every((byte, index) => bytes[index] === byte);
}

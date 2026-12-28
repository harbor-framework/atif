// A streaming gzip decoder (RFC 1951 and RFC 1952).
//
// The web standard DecompressionStream is not sufficient for ATIF files. EventWriter of the Python SDK
// continues an existing .gz file by default, and then it adds a gzip member. DecompressionStream
// refuses a file with more than one member in browsers, and in Node.js 24 or later.

const WINDOW_SIZE = 32768;
const OUTPUT_SIZE = 65536;
const MAX_MATCH = 258;
const MAX_CODE_LENGTH = 15;

const LENGTH_BASE = [
  3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115, 131,
  163, 195, 227, 258,
];
const LENGTH_EXTRA = [
  0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0,
];
const DISTANCE_BASE = [
  1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193, 257, 385, 513, 769, 1025, 1537, 2049,
  3073, 4097, 6145, 8193, 12289, 16385, 24577,
];
const DISTANCE_EXTRA = [
  0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13,
];
const CODE_LENGTH_ORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15];

/** The symbols 16, 17 and 18 repeat a code length: the base and the extra bits of the number. */
const REPEATS = [
  [3, 2],
  [3, 3],
  [11, 7],
];

const HAS_CRC = 2;
const HAS_EXTRA = 4;
const HAS_NAME = 8;
const HAS_COMMENT = 16;

const CRC_TABLE = Uint32Array.from({ length: 256 }, (_, byte) => {
  let crc = byte;
  for (let bit = 0; bit < 8; bit++) crc = crc & 1 ? (crc >>> 1) ^ 0xedb88320 : crc >>> 1;
  return crc;
});

/** Each entry is `symbol << 4 | length`, or 0. The index is the next bits of the input. */
type HuffmanTable = Uint16Array;

/** Yields decoded bytes, or undefined when it needs input. */
type Steps<Result = void> = Generator<Uint8Array | undefined, Result, void>;

export class GzipError extends Error {}

/** The data stops before the end of the gzip stream. */
export class CutGzipError extends GzipError {}

/** Call `read` until it returns undefined, then `push` the next bytes. */
export class Gunzip {
  #input: Uint8Array = new Uint8Array(0);
  #position = 0;
  #bits = 0;
  #bitCount = 0;

  // The output starts with the last WINDOW_SIZE bytes, because a match can copy from them.
  readonly #output = new Uint8Array(WINDOW_SIZE + OUTPUT_SIZE + MAX_MATCH);
  #outputStart = 0;
  #outputEnd = 0;
  #memberSize = 0;
  #crc = -1;

  #isComplete = false;
  readonly #steps = this.#readMembers();

  push(chunk: Uint8Array): void {
    this.#input = chunk;
    this.#position = 0;
  }

  /** Returns the next decoded bytes (about 64 KiB at most), or undefined when it needs input. */
  read(): Uint8Array | undefined {
    return this.#steps.next().value ?? undefined;
  }

  /** True when the input so far ends at the end of a member. If not, the input is cut. */
  get isComplete(): boolean {
    return this.#isComplete;
  }

  *#readMembers(): Steps {
    try {
      for (let isFirst = true; ; isFirst = false) {
        this.#isComplete = !isFirst;
        let byte = yield* this.#readBits(8);
        // Some tools add NUL bytes after a member.
        while (byte === 0 && !isFirst) byte = yield* this.#readBits(8);
        this.#isComplete = false;
        if (byte !== 0x1f || (yield* this.#readBits(8)) !== 0x8b) {
          throw new GzipError(isFirst ? "not a gzip stream" : "data after the gzip stream");
        }
        yield* this.#readHeader();
        yield* this.#readBlocks();
        yield* this.#readTrailer();
      }
    } catch (error) {
      // First give the bytes from before the error.
      yield* this.#giveOutput();
      throw error;
    }
  }

  *#readHeader(): Steps {
    if ((yield* this.#readBits(8)) !== 8) throw new GzipError("unknown compression method");
    const flags = yield* this.#readBits(8);
    if (flags & 0xe0) throw new GzipError("unknown header flags");
    yield* this.#skipBytes(6);
    if (flags & HAS_EXTRA) yield* this.#skipBytes(yield* this.#readBits(16));
    if (flags & HAS_NAME) while ((yield* this.#readBits(8)) !== 0);
    if (flags & HAS_COMMENT) while ((yield* this.#readBits(8)) !== 0);
    if (flags & HAS_CRC) yield* this.#skipBytes(2);
  }

  *#readBlocks(): Steps {
    for (let isLast = false; !isLast; ) {
      isLast = (yield* this.#readBits(1)) === 1;
      const type = yield* this.#readBits(2);
      if (type === 0) yield* this.#copyStored();
      else if (type === 1) yield* this.#readSymbols(FIXED_LITERALS, FIXED_DISTANCES);
      else if (type === 2) yield* this.#readSymbols(...(yield* this.#readTables()));
      else throw new GzipError("invalid block type");
    }
  }

  *#readTrailer(): Steps {
    yield* this.#giveOutput();
    this.#takeBits(this.#bitCount & 7);
    const crc = (yield* this.#readBits(16)) + (yield* this.#readBits(16)) * 65536;
    const size = (yield* this.#readBits(16)) + (yield* this.#readBits(16)) * 65536;
    if (crc !== ~this.#crc >>> 0) throw new GzipError("wrong checksum");
    if (size !== this.#memberSize % 2 ** 32) throw new GzipError("wrong size");
    this.#crc = -1;
    this.#memberSize = 0;
  }

  *#copyStored(): Steps {
    this.#takeBits(this.#bitCount & 7);
    let left = yield* this.#readBits(16);
    if (((yield* this.#readBits(16)) ^ left) !== 0xffff)
      throw new GzipError("invalid stored block");
    while (left > 0) {
      yield* this.#giveOutput();
      if (this.#position === this.#input.length) yield undefined;
      const end = this.#position + Math.min(left, OUTPUT_SIZE);
      const bytes = this.#input.subarray(this.#position, end);
      this.#output.set(bytes, this.#outputEnd);
      this.#outputEnd += bytes.length;
      this.#position += bytes.length;
      left -= bytes.length;
    }
  }

  *#readTables(): Steps<[literals: HuffmanTable, distances: HuffmanTable]> {
    const literalCount = (yield* this.#readBits(5)) + 257;
    const distanceCount = (yield* this.#readBits(5)) + 1;
    const codeLengthCount = (yield* this.#readBits(4)) + 4;
    if (literalCount > 286 || distanceCount > 30) throw new GzipError("too many codes");
    const codeLengths = new Array<number>(19).fill(0);
    for (const symbol of CODE_LENGTH_ORDER.slice(0, codeLengthCount)) {
      codeLengths[symbol] = yield* this.#readBits(3);
    }
    const table = buildTable(codeLengths);

    const lengths: number[] = [];
    while (lengths.length < literalCount + distanceCount) {
      while (!this.#hasCode(table)) yield* this.#needInput();
      const symbol = this.#takeCode(table);
      if (symbol < 16) {
        lengths.push(symbol);
        continue;
      }
      const value = symbol === 16 ? lengths.at(-1) : 0;
      if (value === undefined) throw new GzipError("invalid code lengths");
      const [base, extra] = REPEATS[symbol - 16] as [number, number];
      for (let left = base + (yield* this.#readBits(extra)); left > 0; left--) lengths.push(value);
    }
    if (lengths.length > literalCount + distanceCount) throw new GzipError("invalid code lengths");
    if (lengths[256] === 0) throw new GzipError("a block has no end code");
    return [buildTable(lengths.slice(0, literalCount)), buildTable(lengths.slice(literalCount))];
  }

  /** The hot loop. It does not use readBits, because a generator call for each symbol is slow. */
  *#readSymbols(literals: HuffmanTable, distances: HuffmanTable): Steps {
    for (;;) {
      if (this.#outputEnd >= this.#outputStart + OUTPUT_SIZE) yield* this.#giveOutput();
      while (!this.#hasCode(literals)) yield* this.#needInput();
      const symbol = this.#takeCode(literals);
      if (symbol < 256) {
        this.#output[this.#outputEnd++] = symbol;
        continue;
      }
      if (symbol === 256) return;
      if (symbol > 285) throw new GzipError("invalid length code");
      const lengthExtra = LENGTH_EXTRA[symbol - 257] as number;
      while (!this.#hasBits(lengthExtra)) yield* this.#needInput();
      const length = (LENGTH_BASE[symbol - 257] as number) + this.#takeBits(lengthExtra);

      while (!this.#hasCode(distances)) yield* this.#needInput();
      const distanceSymbol = this.#takeCode(distances);
      if (distanceSymbol > 29) throw new GzipError("invalid distance code");
      const distanceExtra = DISTANCE_EXTRA[distanceSymbol] as number;
      while (!this.#hasBits(distanceExtra)) yield* this.#needInput();
      const distance = (DISTANCE_BASE[distanceSymbol] as number) + this.#takeBits(distanceExtra);
      this.#copyMatch(length, distance);
    }
  }

  #copyMatch(length: number, distance: number): void {
    const output = this.#output;
    let to = this.#outputEnd;
    let from = to - distance;
    // A match cannot start before the member.
    if (from < 0 || from < this.#outputStart - this.#memberSize) {
      throw new GzipError("invalid distance");
    }
    for (const end = to + length; to < end; ) output[to++] = output[from++] as number;
    this.#outputEnd = to;
  }

  *#skipBytes(count: number): Steps {
    for (let left = count; left > 0; left--) yield* this.#readBits(8);
  }

  /** Reads 16 bits at most. */
  *#readBits(count: number): Steps<number> {
    while (!this.#hasBits(count)) yield* this.#needInput();
    return this.#takeBits(count);
  }

  /** Moves input to the bit buffer. False: the input has fewer than `count` bits. */
  #hasBits(count: number): boolean {
    while (this.#bitCount < count && this.#position < this.#input.length) {
      this.#bits |= (this.#input[this.#position++] as number) << this.#bitCount;
      this.#bitCount += 8;
    }
    return this.#bitCount >= count;
  }

  #takeBits(count: number): number {
    const value = this.#bits & ((1 << count) - 1);
    this.#bits >>>= count;
    this.#bitCount -= count;
    return value;
  }

  /** False: the input ends in the code. */
  #hasCode(table: HuffmanTable): boolean {
    if (this.#hasBits(MAX_CODE_LENGTH)) return true;
    const length = (table[this.#bits & (table.length - 1)] as number) & 15;
    return length > 0 && length <= this.#bitCount;
  }

  #takeCode(table: HuffmanTable): number {
    const entry = table[this.#bits & (table.length - 1)] as number;
    if (entry === 0) throw new GzipError("invalid code");
    this.#takeBits(entry & 15);
    return entry >>> 4;
  }

  *#needInput(): Steps {
    yield* this.#giveOutput();
    yield undefined;
  }

  *#giveOutput(): Steps {
    if (this.#outputEnd === this.#outputStart) return;
    const chunk = this.#output.slice(this.#outputStart, this.#outputEnd);
    let crc = this.#crc;
    for (const byte of chunk) crc = (CRC_TABLE[(crc ^ byte) & 255] as number) ^ (crc >>> 8);
    this.#crc = crc;
    this.#memberSize += chunk.length;
    if (this.#outputEnd > WINDOW_SIZE) {
      this.#output.copyWithin(0, this.#outputEnd - WINDOW_SIZE, this.#outputEnd);
      this.#outputEnd = WINDOW_SIZE;
    }
    this.#outputStart = this.#outputEnd;
    yield chunk;
  }
}

const FIXED_LITERALS = buildTable(
  Array.from({ length: 288 }, (_, symbol) =>
    symbol < 144 ? 8 : symbol < 256 ? 9 : symbol < 280 ? 7 : 8,
  ),
);
const FIXED_DISTANCES = buildTable(new Array(32).fill(5));

function buildTable(lengths: ArrayLike<number>): HuffmanTable {
  const symbols = Array.from(lengths, (length, symbol) => ({ length, symbol }))
    .filter(({ length }) => length > 0)
    .sort((a, b) => a.length - b.length || a.symbol - b.symbol);
  const bits = symbols.at(-1)?.length ?? 0;
  const table = new Uint16Array(1 << bits);
  // `next` is the start of the next code, as a number of `bits` bits.
  let next = 0;
  for (const { length, symbol } of symbols) {
    if (next >= table.length) throw new GzipError("invalid code lengths");
    let index = 0;
    for (let bit = 0; bit < bits; bit++) index |= ((next >>> bit) & 1) << (bits - 1 - bit);
    for (; index < table.length; index += 1 << length) table[index] = (symbol << 4) | length;
    next += 1 << (bits - length);
  }
  // RFC 1951 permits an incomplete code only for one distance, which then uses 1 bit.
  if (next !== table.length && !(symbols.length === 1 && bits === 1)) {
    throw new GzipError("invalid code lengths");
  }
  return table;
}

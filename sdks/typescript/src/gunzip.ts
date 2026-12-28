// A streaming gzip decoder (RFC 1951 and RFC 1952).
//
// The web standard DecompressionStream is not sufficient for ATIF files:
// - It refuses a file with more than one gzip member. EventWriter of the Python SDK writes such files
//   each time that it continues an existing file.
// - When a file is cut, it can drop data that it decoded before the cut. A reader of events must keep
//   each complete line.

const WINDOW_SIZE = 32768;
const OUTPUT_SIZE = 65536;
const MAX_MATCH = 258;
const MAX_HEADER_SIZE = 1 << 17;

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

const HEADER_CRC = 2;
const HEADER_EXTRA = 4;
const HEADER_NAME = 8;
const HEADER_COMMENT = 16;
const HEADER_RESERVED = 0xe0;

const CRC_TABLE = Uint32Array.from({ length: 256 }, (_, byte) => {
  let crc = byte;
  for (let bit = 0; bit < 8; bit++) crc = crc & 1 ? (crc >>> 1) ^ 0xedb88320 : crc >>> 1;
  return crc;
});

/** Each entry is `symbol << 4 | length`. The index is the next `bits` bits of the input. */
interface HuffmanTable {
  entries: Uint16Array;
  bits: number;
}

export class GzipError extends Error {}

/** Thrown inside the decoder only: the state goes back to the last mark and waits for `push`. */
const NEED_INPUT = Symbol("need input");

/** Call `read` until it returns undefined, then `push` the next bytes. */
export class Gunzip {
  #step: () => void = this.#readHeader;
  #error: unknown;

  #input: Uint8Array = new Uint8Array(0);
  #position = 0;
  #bits = 0;
  #bitCount = 0;
  #mark = { position: 0, bits: 0, bitCount: 0 };

  // The output starts with the last WINDOW_SIZE bytes, because a match can copy from them.
  readonly #output = new Uint8Array(WINDOW_SIZE + OUTPUT_SIZE + MAX_MATCH);
  #outputStart = 0;
  #outputEnd = 0;

  #headerFields = 0;
  #headerSize = 0;
  #skipLeft = 0;
  #members = 0;
  #memberSize = 0;
  #crc = -1;
  #crcEnd = 0;

  #isLastBlock = false;
  #storedLeft = 0;
  #literals: HuffmanTable = FIXED_LITERALS;
  #distances: HuffmanTable = FIXED_DISTANCES;

  push(chunk: Uint8Array): void {
    this.#returnWholeBytes();
    const rest = this.#input.subarray(this.#position);
    if (rest.length === 0) {
      this.#input = chunk;
    } else {
      this.#input = new Uint8Array(rest.length + chunk.length);
      this.#input.set(rest);
      this.#input.set(chunk, rest.length);
    }
    this.#position = 0;
  }

  /** Returns the next decoded bytes (about 64 KiB at most), or undefined when it needs input. */
  read(): Uint8Array | undefined {
    if (this.#error !== undefined) throw this.#error;
    try {
      while (this.#outputEnd < this.#outputStart + OUTPUT_SIZE) {
        this.#setMark();
        this.#step();
      }
    } catch (error) {
      if (error === NEED_INPUT) {
        this.#position = this.#mark.position;
        this.#bits = this.#mark.bits;
        this.#bitCount = this.#mark.bitCount;
      } else {
        // First return the bytes from before the error.
        this.#error = error;
        if (this.#outputEnd === this.#outputStart) throw error;
      }
    }
    if (this.#outputEnd === this.#outputStart) return undefined;
    const chunk = this.#output.slice(this.#outputStart, this.#outputEnd);
    this.#updateCrc();
    if (this.#outputEnd > WINDOW_SIZE) {
      this.#output.copyWithin(0, this.#outputEnd - WINDOW_SIZE, this.#outputEnd);
      this.#outputEnd = WINDOW_SIZE;
      this.#crcEnd = WINDOW_SIZE;
    }
    this.#outputStart = this.#outputEnd;
    return chunk;
  }

  /** True when the input so far ends at the end of a member. If not, the input is cut. */
  get isComplete(): boolean {
    return (
      this.#members > 0 &&
      this.#step === this.#readHeader &&
      this.#input.subarray(this.#position).every((byte) => byte === 0)
    );
  }

  #readHeader(): void {
    // Some tools add NUL bytes after a member.
    let first = this.#readBits(8);
    while (this.#members > 0 && first === 0) {
      this.#setMark();
      first = this.#readBits(8);
    }
    if (first !== 0x1f || this.#readBits(8) !== 0x8b) {
      throw new GzipError(this.#members > 0 ? "data after the gzip stream" : "not a gzip stream");
    }
    if (this.#readBits(8) !== 8) throw new GzipError("unknown compression method");
    const flags = this.#readBits(8);
    if (flags & HEADER_RESERVED) throw new GzipError("unknown header flags");
    this.#readBits(16);
    this.#readBits(16);
    this.#readBits(16);
    this.#headerFields = flags & (HEADER_EXTRA | HEADER_NAME | HEADER_COMMENT | HEADER_CRC);
    this.#headerSize = 0;
    this.#step = this.#readHeaderField;
  }

  /** Reads a small part of the optional fields, because a header can be long and the chunks small. */
  #readHeaderField(): void {
    const fields = this.#headerFields;
    if (this.#skipLeft > 0) {
      this.#readBits(8);
      this.#skipLeft--;
    } else if (fields & HEADER_EXTRA) {
      this.#skipLeft = this.#readBits(16);
      this.#headerFields ^= HEADER_EXTRA;
    } else if (fields & (HEADER_NAME | HEADER_COMMENT)) {
      if (this.#readBits(8) === 0) {
        this.#headerFields ^= fields & HEADER_NAME ? HEADER_NAME : HEADER_COMMENT;
      } else if (++this.#headerSize > MAX_HEADER_SIZE) {
        throw new GzipError("the header is too long");
      }
    } else {
      if (fields & HEADER_CRC) this.#readBits(16);
      this.#startMember();
    }
  }

  #startMember(): void {
    this.#members++;
    this.#memberSize = 0;
    this.#crc = -1;
    this.#crcEnd = this.#outputEnd;
    this.#step = this.#readBlock;
  }

  #readBlock(): void {
    const isLastBlock = this.#readBits(1) === 1;
    const type = this.#readBits(2);
    if (type === 0) {
      this.#returnWholeBytes();
      this.#bits = 0;
      this.#bitCount = 0;
      const length = this.#readBits(16);
      if ((this.#readBits(16) ^ length) !== 0xffff) throw new GzipError("invalid stored block");
      this.#storedLeft = length;
      this.#step = this.#copyStored;
    } else if (type === 1) {
      this.#literals = FIXED_LITERALS;
      this.#distances = FIXED_DISTANCES;
      this.#step = this.#readSymbols;
    } else if (type === 2) {
      this.#readTables();
      this.#step = this.#readSymbols;
    } else {
      throw new GzipError("invalid block type");
    }
    this.#isLastBlock = isLastBlock;
  }

  #readTables(): void {
    const literalCount = this.#readBits(5) + 257;
    const distanceCount = this.#readBits(5) + 1;
    const codeLengthCount = this.#readBits(4) + 4;
    if (literalCount > 286 || distanceCount > 30) throw new GzipError("too many codes");
    const codeLengths = new Uint8Array(19);
    for (const symbol of CODE_LENGTH_ORDER.slice(0, codeLengthCount)) {
      codeLengths[symbol] = this.#readBits(3);
    }
    const table = buildTable(codeLengths);

    const lengths = new Uint8Array(literalCount + distanceCount);
    for (let index = 0; index < lengths.length; ) {
      const symbol = this.#readSymbol(table);
      if (symbol < 16) {
        lengths[index++] = symbol;
        continue;
      }
      if (symbol === 16 && index === 0) throw new GzipError("invalid code lengths");
      const value = symbol === 16 ? (lengths[index - 1] as number) : 0;
      const repeat =
        symbol === 16
          ? 3 + this.#readBits(2)
          : symbol === 17
            ? 3 + this.#readBits(3)
            : 11 + this.#readBits(7);
      if (index + repeat > lengths.length) throw new GzipError("invalid code lengths");
      lengths.fill(value, index, index + repeat);
      index += repeat;
    }
    if (lengths[256] === 0) throw new GzipError("a block has no end code");
    this.#literals = buildTable(lengths.subarray(0, literalCount));
    this.#distances = buildTable(lengths.subarray(literalCount));
  }

  #copyStored(): void {
    if (this.#storedLeft > 0) {
      const size = Math.min(
        this.#storedLeft,
        this.#input.length - this.#position,
        this.#outputStart + OUTPUT_SIZE - this.#outputEnd,
      );
      if (size === 0) throw NEED_INPUT;
      const end = this.#position + size;
      this.#output.set(this.#input.subarray(this.#position, end), this.#outputEnd);
      this.#position = end;
      this.#outputEnd += size;
      this.#storedLeft -= size;
    }
    if (this.#storedLeft === 0) this.#endBlock();
  }

  /** The hot loop. It works on local copies of the state and stores them after the last symbol. */
  #readSymbols(): void {
    const input = this.#input;
    const inputLength = input.length;
    const output = this.#output;
    const outputLimit = this.#outputStart + OUTPUT_SIZE;
    const literals = this.#literals.entries;
    const literalMask = literals.length - 1;
    const distances = this.#distances.entries;
    const distanceMask = distances.length - 1;
    // A match cannot start before the member.
    const firstByte = this.#crcEnd - this.#memberSize;

    let position = this.#position;
    let bits = this.#bits;
    let bitCount = this.#bitCount;
    let outputEnd = this.#outputEnd;
    let isEndOfBlock = false;

    while (outputEnd < outputLimit) {
      this.#mark.position = position;
      this.#mark.bits = bits;
      this.#mark.bitCount = bitCount;
      this.#outputEnd = outputEnd;

      while (bitCount <= 24 && position < inputLength) {
        bits |= (input[position++] as number) << bitCount;
        bitCount += 8;
      }
      let entry = literals[bits & literalMask] as number;
      let length = entry & 15;
      if (length === 0 || length > bitCount) throw missingCode(this.#literals, length, bitCount);
      bits >>>= length;
      bitCount -= length;
      const symbol = entry >>> 4;
      if (symbol < 256) {
        output[outputEnd++] = symbol;
        continue;
      }
      if (symbol === 256) {
        isEndOfBlock = true;
        break;
      }

      if (symbol > 285) throw new GzipError("invalid length code");
      let extra = LENGTH_EXTRA[symbol - 257] as number;
      if (extra > bitCount) throw NEED_INPUT;
      const matchLength = (LENGTH_BASE[symbol - 257] as number) + (bits & ((1 << extra) - 1));
      bits >>>= extra;
      bitCount -= extra;

      while (bitCount <= 24 && position < inputLength) {
        bits |= (input[position++] as number) << bitCount;
        bitCount += 8;
      }
      entry = distances[bits & distanceMask] as number;
      length = entry & 15;
      if (length === 0 || length > bitCount) throw missingCode(this.#distances, length, bitCount);
      bits >>>= length;
      bitCount -= length;
      const distanceSymbol = entry >>> 4;
      if (distanceSymbol > 29) throw new GzipError("invalid distance code");
      while (bitCount <= 24 && position < inputLength) {
        bits |= (input[position++] as number) << bitCount;
        bitCount += 8;
      }
      extra = DISTANCE_EXTRA[distanceSymbol] as number;
      if (extra > bitCount) throw NEED_INPUT;
      const distance = (DISTANCE_BASE[distanceSymbol] as number) + (bits & ((1 << extra) - 1));
      bits >>>= extra;
      bitCount -= extra;

      let from = outputEnd - distance;
      if (from < firstByte || from < 0) throw new GzipError("invalid distance");
      for (const end = outputEnd + matchLength; outputEnd < end; ) {
        output[outputEnd++] = output[from++] as number;
      }
    }

    this.#position = position;
    this.#bits = bits;
    this.#bitCount = bitCount;
    this.#outputEnd = outputEnd;
    if (isEndOfBlock) this.#endBlock();
  }

  #endBlock(): void {
    this.#step = this.#isLastBlock ? this.#readTrailer : this.#readBlock;
  }

  #readTrailer(): void {
    this.#returnWholeBytes();
    this.#bits = 0;
    this.#bitCount = 0;
    const crc = this.#readBits(16) + this.#readBits(16) * 65536;
    const size = this.#readBits(16) + this.#readBits(16) * 65536;
    this.#updateCrc();
    if (crc !== ~this.#crc >>> 0) throw new GzipError("wrong checksum");
    if (size !== this.#memberSize % 2 ** 32) throw new GzipError("wrong size");
    this.#step = this.#readHeader;
  }

  #updateCrc(): void {
    let crc = this.#crc;
    for (let index = this.#crcEnd; index < this.#outputEnd; index++) {
      crc = (CRC_TABLE[(crc ^ (this.#output[index] as number)) & 255] as number) ^ (crc >>> 8);
    }
    this.#crc = crc;
    this.#memberSize += this.#outputEnd - this.#crcEnd;
    this.#crcEnd = this.#outputEnd;
  }

  #setMark(): void {
    this.#mark.position = this.#position;
    this.#mark.bits = this.#bits;
    this.#mark.bitCount = this.#bitCount;
  }

  /** Gives the bytes that wait in the bit buffer back to the input. Less than 8 bits stay. */
  #returnWholeBytes(): void {
    this.#position -= this.#bitCount >>> 3;
    this.#bitCount &= 7;
    this.#bits &= (1 << this.#bitCount) - 1;
  }

  #fill(count: number): boolean {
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

  /** Reads 16 bits at most. */
  #readBits(count: number): number {
    if (!this.#fill(count)) throw NEED_INPUT;
    return this.#takeBits(count);
  }

  #readSymbol(table: HuffmanTable): number {
    this.#fill(table.bits);
    const entry = table.entries[this.#bits & (table.entries.length - 1)] as number;
    const length = entry & 15;
    if (length === 0 || length > this.#bitCount) throw missingCode(table, length, this.#bitCount);
    this.#takeBits(length);
    return entry >>> 4;
  }
}

/** The bits do not match a code: the code is not valid, or some of its bits are not there yet. */
function missingCode(table: HuffmanTable, length: number, bitCount: number): unknown {
  return length === 0 && bitCount >= table.bits ? new GzipError("invalid code") : NEED_INPUT;
}

const FIXED_LITERALS = buildTable(
  Uint8Array.from({ length: 288 }, (_, symbol) =>
    symbol < 144 ? 8 : symbol < 256 ? 9 : symbol < 280 ? 7 : 8,
  ),
);
const FIXED_DISTANCES = buildTable(new Uint8Array(32).fill(5));

function buildTable(lengths: Uint8Array): HuffmanTable {
  const bits = lengths.reduce((a, b) => Math.max(a, b), 0);
  const size = 1 << bits;
  const entries = new Uint16Array(size);
  let code = 0;
  let codes = 0;
  for (let length = 1; length <= bits; length++) {
    code <<= 1;
    for (let symbol = 0; symbol < lengths.length; symbol++) {
      if (lengths[symbol] !== length) continue;
      if (code >= 1 << length) throw new GzipError("invalid code lengths");
      let reversed = 0;
      for (let bit = 0; bit < length; bit++) reversed |= ((code >>> bit) & 1) << (length - 1 - bit);
      for (let index = reversed; index < size; index += 1 << length) {
        entries[index] = (symbol << 4) | length;
      }
      code++;
      codes++;
    }
  }
  // RFC 1951 permits an incomplete code only for one distance, which then uses 1 bit.
  if (code !== size && !(codes <= 1 && bits <= 1)) throw new GzipError("invalid code lengths");
  return { entries, bits };
}

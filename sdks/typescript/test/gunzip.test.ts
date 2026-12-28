import assert from "node:assert/strict";
import { test } from "node:test";
import { constants, gzipSync } from "node:zlib";
import { Gunzip } from "../src/gunzip.ts";
import { createRandom } from "./helpers.ts";

/** Decodes the chunks and returns the bytes from before an error, if there is one. */
function decode(chunks: Uint8Array[]) {
  const decoder = new Gunzip();
  const out: Uint8Array[] = [];
  let error: unknown;
  try {
    for (const chunk of chunks) {
      decoder.push(chunk);
      for (let part = decoder.read(); part !== undefined; part = decoder.read()) out.push(part);
    }
  } catch (caught) {
    error = caught;
  }
  return { bytes: Buffer.concat(out), error, isComplete: decoder.isComplete };
}

function split(bytes: Uint8Array, random: () => number, maxSize: number): Uint8Array[] {
  const chunks: Uint8Array[] = [];
  for (let start = 0; start < bytes.length; ) {
    const end = start + 1 + Math.floor(random() * maxSize);
    chunks.push(bytes.subarray(start, end));
    start = end;
  }
  return chunks;
}

/** Random data with runs, repeats and noise, so that zlib uses each kind of block. */
function createData(random: () => number, size: number): Buffer {
  const data = Buffer.alloc(size);
  for (let end = 0; end < size; ) {
    const length = 1 + Math.floor(random() * 3000);
    const distance = 1 + Math.floor(random() * 40000);
    const kind = random();
    for (let index = end; index < Math.min(size, end + length); index++) {
      const isCopy = kind < 0.6 && index >= distance;
      data[index] = isCopy ? (data[index - distance] ?? 0) : random() * (kind < 0.8 ? 256 : 12);
    }
    end += length;
  }
  return data;
}

test("it decodes what zlib writes, for each level, strategy and split", () => {
  const random = createRandom(7);
  const { Z_FIXED, Z_HUFFMAN_ONLY, Z_RLE, Z_DEFAULT_STRATEGY } = constants;
  for (const strategy of [Z_DEFAULT_STRATEGY, Z_FIXED, Z_HUFFMAN_ONLY, Z_RLE]) {
    for (const level of [0, 1, 6, 9]) {
      for (const size of [0, 1, 1000, 65536, 300_000]) {
        const data = createData(random, size);
        const gzip = gzipSync(data, { level, strategy });
        for (const chunks of [[gzip], split(gzip, random, 3000), split(gzip, random, 7)]) {
          const { bytes, error, isComplete } = decode(chunks);
          assert.equal(error, undefined);
          assert.ok(isComplete);
          assert.ok(bytes.equals(data), `level ${level}, strategy ${strategy}, size ${size}`);
        }
      }
    }
  }
});

test("a cut stream gives a correct start and is not complete", () => {
  const random = createRandom(8);
  const data = createData(random, 100_000);
  const gzip = gzipSync(data);
  for (let round = 0; round < 200; round++) {
    const { bytes, error, isComplete } = decode([
      gzip.subarray(0, Math.floor(random() * gzip.length)),
    ]);
    assert.equal(error, undefined);
    assert.ok(!isComplete);
    assert.ok(bytes.equals(data.subarray(0, bytes.length)));
  }
});

test("a changed byte gives an error or an incomplete stream, never wrong data as complete", () => {
  const random = createRandom(9);
  const data = createData(random, 20_000);
  const gzip = gzipSync(data);
  for (let round = 0; round < 1000; round++) {
    const changed = Buffer.from(gzip);
    const index = Math.floor(random() * gzip.length);
    changed[index] = (changed[index] ?? 0) ^ (1 + Math.floor(random() * 255));
    const { bytes, error, isComplete } = decode([changed]);
    if (error === undefined && isComplete) assert.ok(bytes.equals(data));
  }
});

test("it reads all optional header fields", () => {
  const plain = gzipSync("hello");
  const header = Buffer.from(plain.subarray(0, 10));
  header[3] = 2 | 4 | 8 | 16;
  const fields = Buffer.from("\x03\x00abcname\0comment\0\x01\x02", "latin1");
  const { bytes, isComplete } = decode([Buffer.concat([header, fields, plain.subarray(10)])]);
  assert.equal(bytes.toString(), "hello");
  assert.ok(isComplete);
});

test("a long header in small chunks does not take a quadratic time", () => {
  const start = performance.now();
  const data = gzipSync("data");
  const extra = new Uint8Array(65535).fill(1);
  const name = new Uint8Array(100_000).fill(0x61);
  const header = [0x1f, 0x8b, 8, 4 + 8, 0, 0, 0, 0, 0, 3, 0xff, 0xff];
  const file = Buffer.concat([
    Buffer.from(header),
    extra,
    name,
    Buffer.alloc(1),
    data.subarray(10),
  ]);
  const { bytes, error, isComplete } = decode(Array.from(file, (byte) => Uint8Array.of(byte)));
  assert.equal(error, undefined);
  assert.equal(bytes.toString(), "data");
  assert.ok(isComplete);
  assert.ok(performance.now() - start < 10_000);
});

test("one call gives a small part of the data, also when the input grows very much", () => {
  const decoder = new Gunzip();
  decoder.push(gzipSync(new Uint8Array(64 * 1024 * 1024)));
  assert.ok((decoder.read()?.length ?? 0) < 66_000);
});

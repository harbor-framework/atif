import fs from "node:fs";
import path from "node:path";
import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";
import {
  type AtifRecord,
  type Finding,
  iterRecords,
  type ReadOptions,
  type Source,
} from "../src/index.ts";

setFlagsFromString("--expose-gc");
const collectGarbage = runInNewContext("gc") as () => void;

const CONFORMANCE_DIR = path.resolve(import.meta.dirname, "../../../conformance");

export interface ConformanceCase {
  id: string;
  /** The rule slugs that the case expects. */
  rules: string[];
  input: Buffer;
  /** Only in suites that compare an output. */
  expected?: Buffer;
  /** Some consolidation cases are not valid on purpose. */
  allow_invalid_input?: boolean;
  allow_invalid_output?: boolean;
}

export function loadCases(suite: string): ConformanceCase[] {
  return fs
    .readdirSync(path.join(CONFORMANCE_DIR, suite), { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map(({ name }) => {
      const dir = path.join(CONFORMANCE_DIR, suite, name);
      const files = fs.readdirSync(dir);
      const read = (prefix: string) => {
        const file = files.find((candidate) => candidate.startsWith(prefix));
        return file === undefined ? undefined : fs.readFileSync(path.join(dir, file));
      };
      const input = read("input.");
      if (input === undefined) throw new Error(`${dir} has no input file`);
      const expected = read("expected.");
      const metadata = JSON.parse(read("case.json")?.toString() ?? "{}");
      return {
        rules: [],
        ...metadata,
        id: `${suite}/${name}`,
        input,
        ...(expected && { expected }),
      };
    });
}

export async function readAll(
  source: Source,
  options: Omit<ReadOptions, "onFinding"> = {},
): Promise<{ records: AtifRecord[]; findings: Finding[] }> {
  const findings: Finding[] = [];
  const onFinding = (finding: Finding) => findings.push(finding);
  const records = await Array.fromAsync(iterRecords(source, { ...options, onFinding }));
  return { records: records as AtifRecord[], findings };
}

export function rulesOf(findings: Finding[]): string[] {
  return [...new Set(findings.map((finding) => finding.rule_id))].sort();
}

/** A generator of numbers from 0 to 1 that gives the same numbers for the same seed (mulberry32). */
export function createRandom(seed: number): () => number {
  let state = seed;
  return () => {
    state = (state + 0x6d2b79f5) | 0;
    let mixed = Math.imul(state ^ (state >>> 15), 1 | state);
    mixed = (mixed + Math.imul(mixed ^ (mixed >>> 7), 61 | mixed)) ^ mixed;
    return ((mixed ^ (mixed >>> 14)) >>> 0) / 2 ** 32;
  };
}

/** Splits the bytes at random places. Many chunks have 1 to 4 bytes, and some are empty. */
export async function* splitAtRandom(bytes: Uint8Array, random: () => number) {
  for (let start = 0; start < bytes.length; ) {
    const size = Math.floor(random() * (random() < 0.5 ? 5 : 400));
    yield bytes.subarray(start, start + size);
    start += size;
  }
}

/** The size of the live objects. */
export function measureHeap(): number {
  collectGarbage();
  return process.memoryUsage().heapUsed;
}

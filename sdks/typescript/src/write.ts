import { AtifEncodeError } from "./errors.ts";
import type { AtifRecord, DocumentMeta, EventRecord, ExtensionRecord } from "./generated/types.ts";
import type { UnknownRecord } from "./read.ts";

export interface WriteOptions {
  /** Compress the output with gzip. The default is false. */
  gzip?: boolean;
}

export interface EventWriterOptions {
  /** More fields for the meta record. */
  meta?: Pick<DocumentMeta, "create_time" | "extensions">;
  /** Set event.seq on each event that does not have it. The default is false. */
  autoSeq?: boolean;
  /** The first number for autoSeq. The default is 1. */
  startSeq?: number;
}

const SCHEMA_VERSION = "ATIF-v2.0";

const encoder = new TextEncoder();

/**
 * Returns the record as one line of JSON, without a line ending. A BigInt keeps its digits.
 * A value that JSON cannot hold (for example NaN) is an AtifEncodeError that names the field.
 */
export function dumpRecord(record: AtifRecord | UnknownRecord): string {
  try {
    checkValue(record, []);
    return JSON.stringify(record, replaceValue);
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    throw new AtifEncodeError(`cannot write the record: ${error.message}`, { cause: error });
  }
}

/**
 * Writes a document and closes the sink. When there is an error, it aborts the sink.
 *
 * The first record must be the meta record. For events without a meta record, it adds one.
 */
export async function writeRecords(
  records: Iterable<AtifRecord | UnknownRecord> | AsyncIterable<AtifRecord | UnknownRecord>,
  sink: WritableStream<Uint8Array>,
  options: WriteOptions = {},
): Promise<void> {
  if (options.gzip) {
    const compression = new CompressionStream("gzip");
    const results = await Promise.allSettled([
      compression.readable.pipeTo(sink),
      writeRecords(records, compression.writable as WritableStream<Uint8Array>),
    ]);
    // An error of the records also stops the pipe, and an error of the sink also stops the records.
    const errors = results.flatMap((result) =>
      result.status === "rejected" ? [result.reason] : [],
    );
    if (errors.length > 0)
      throw errors.find((error) => error instanceof AtifEncodeError) ?? errors[0];
    return;
  }

  const writer = sink.getWriter();
  try {
    let isFirst = true;
    for await (const record of records) {
      if (isFirst && record.type === "event") await writer.write(encodeLine(createMeta()));
      else if (isFirst !== (record.type === "meta")) {
        throw new AtifEncodeError(
          isFirst ? "the first record must be the meta record" : "a second meta record",
        );
      }
      isFirst = false;
      await writer.write(encodeLine(record));
    }
    if (isFirst) throw new AtifEncodeError("a document must have a minimum of one record");
    await writer.close();
  } catch (error) {
    await writer.abort(error).catch(() => {});
    throw error;
  } finally {
    writer.releaseLock();
  }
}

/**
 * Writes an events document one record at a time, for an agent that is still running. It writes the
 * meta record first. When `write` resolves, the sink has the record.
 */
export class EventWriter {
  readonly #writer: WritableStreamDefaultWriter<Uint8Array>;
  readonly #autoSeq: boolean;
  #lastSeq: number;

  constructor(sink: WritableStream<Uint8Array>, options: EventWriterOptions = {}) {
    const { meta, autoSeq = false, startSeq = 1 } = options;
    if (!Number.isSafeInteger(startSeq) || startSeq < 1) {
      throw new RangeError(`startSeq must be an integer from 1, got ${startSeq}`);
    }
    this.#autoSeq = autoSeq;
    this.#lastSeq = startSeq - 1;
    const line = encodeLine(createMeta(meta));
    this.#writer = sink.getWriter();
    // When this fails, the stream has an error, and the next call reports it.
    this.#writer.write(line).catch(() => {});
  }

  /** Calls without await keep their order. An invalid record is refused and changes nothing. */
  async write(record: EventRecord | ExtensionRecord): Promise<void> {
    if (record.type !== "event" && record.type !== "extension") {
      const { type } = record as { type: unknown };
      throw new AtifEncodeError(`an events document cannot have a record of the type "${type}"`);
    }
    let lastSeq = this.#lastSeq;
    let output = record;
    if (record.type === "event") {
      checkEnvelope(record);
      if (this.#autoSeq) {
        const seq = record.event.seq ?? lastSeq + 1;
        output = { ...record, event: { ...record.event, seq } };
        lastSeq = Math.max(lastSeq, seq);
      }
    }
    const line = encodeLine(output);
    this.#lastSeq = lastSeq;
    await this.#writer.write(line);
  }

  /** Closes the sink. */
  async close(): Promise<void> {
    await this.#writer.close();
  }
}

function createMeta(more: EventWriterOptions["meta"] = {}): AtifRecord {
  const meta: DocumentMeta = { schema_version: SCHEMA_VERSION, document_type: "events", ...more };
  return { type: "meta", meta };
}

function encodeLine(record: AtifRecord | UnknownRecord): Uint8Array {
  return encoder.encode(`${dumpRecord(record)}\n`);
}

/** The "Envelope identifier rules" of SPEC.md. */
function checkEnvelope({ event, session_id, trajectory_id }: EventRecord): void {
  if (typeof event !== "object" || event === null) {
    throw new AtifEncodeError("an event record must have an event object");
  }
  if (event.session === undefined) {
    if (!trajectory_id) throw new AtifEncodeError("the event must have a trajectory_id");
  } else {
    if (!session_id) throw new AtifEncodeError("a session event must have a session_id");
    if (trajectory_id !== undefined) {
      throw new AtifEncodeError("a session event cannot have a trajectory_id");
    }
  }
  if (event.seq !== undefined && !Number.isSafeInteger(event.seq)) {
    throw new AtifEncodeError(`event.seq must be an integer, got ${event.seq}`);
  }
}

/** Refuses each value that JSON.stringify changes or drops with no error. */
function checkValue(value: unknown, path: string[]): void {
  switch (typeof value) {
    case "boolean":
    case "bigint":
      return;
    case "number":
      if (!Number.isFinite(value)) throw cannotWrite(String(value), path);
      return;
    case "string":
      if (!value.isWellFormed()) throw cannotWrite("a string with a lone surrogate", path);
      return;
    case "object":
      break;
    default:
      throw cannotWrite(typeof value, path);
  }
  if (value === null) return;
  if (Array.isArray(value)) {
    for (let index = 0; index < value.length; index++) {
      path.push(String(index));
      checkValue(value[index], path);
      path.pop();
    }
    return;
  }
  if (!isPlainObject(value)) {
    throw cannotWrite(`an instance of ${value.constructor?.name ?? "a class"}`, path);
  }
  for (const [key, item] of Object.entries(value)) {
    path.push(key);
    if (!key.isWellFormed()) throw cannotWrite("a key with a lone surrogate", path);
    // In TypeScript, an optional field can have the value undefined. JSON.stringify omits it.
    if (item !== undefined) checkValue(item, path);
    path.pop();
  }
}

/** Also true for an object from another realm, for example from an iframe. */
function isPlainObject(value: object): boolean {
  const prototype = Object.getPrototypeOf(value);
  return prototype === null || Object.getPrototypeOf(prototype) === null;
}

function cannotWrite(what: string, path: string[]): AtifEncodeError {
  return new AtifEncodeError(`${path.join(".") || "the record"}: cannot write ${what} as JSON`);
}

/**
 * Keeps the numbers that JSON.stringify refuses (BigInt) or changes (-0). It reads the value from
 * the holder, because many programs add a toJSON method to BigInt that changes it into a string.
 */
function replaceValue(this: unknown, key: string, value: unknown): unknown {
  const original = (this as Record<string, unknown>)[key];
  if (typeof original === "bigint") return JSON.rawJSON(String(original));
  if (Object.is(original, -0)) return JSON.rawJSON("-0");
  return value;
}

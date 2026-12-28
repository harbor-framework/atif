import { AtifDecodeError, UnsupportedFormatError, UnsupportedVersionError } from "./errors.ts";
import type { Finding } from "./findings.ts";
import type { AtifRecord } from "./generated/types.ts";
import { isObject, type JsonObject, JsonSyntaxError, normalizeNumbers, parseJson } from "./json.ts";
import {
  type Compression,
  concat,
  decompress,
  type Line,
  type ReadLimits,
  readBytes,
  type Source,
  splitLines,
  TruncatedGzipError,
} from "./lines.ts";

export type StreamFormat = "v2_events" | "v2_trajectories";

export interface DetectedFormat {
  kind: StreamFormat | "v1_trajectory";
  /** Not there when the document does not give it. */
  schemaVersion?: string;
  /** True for an events document that has no meta record on line 1. */
  isHeaderless: boolean;
  compression: Compression;
}

export interface DetectOptions {
  limits?: ReadLimits;
}

export interface ReadOptions extends DetectOptions {
  /** The default is to find the format on the first line. */
  format?: StreamFormat;
  /** What to do with a record of an unknown type. The default is "skip". */
  unknown?: "skip" | "preserve" | "error";
  /** Receives a report of each thing that the reader repairs or skips. */
  onFinding?: (finding: Finding) => void;
}

/** A record of a type that this SDK does not know. */
export interface UnknownRecord {
  type: string;
  [key: string]: unknown;
}

type ParsedRecord = JsonObject & { type: string };

const RECORD_TYPES = new Set(["meta", "event", "session", "trajectory", "step", "extension"]);
const NOT_ONE_LINE = "An ATIF v2 document must have one record on each line";
const V2_VERSION = /^ATIF-v2\.(?:0|[1-9]\d*)$/;

/**
 * Yields the records of an ATIF v2 document, each one as soon as its line is complete.
 *
 * The reader is lenient, as the specification asks, and it does not validate the records.
 * An integer above 2^53 - 1 in free-form JSON (for example in tool arguments) becomes a BigInt.
 */
export function iterRecords(
  source: Source,
  options: ReadOptions & { unknown: "preserve" },
): AsyncGenerator<AtifRecord | UnknownRecord, void, undefined>;
export function iterRecords(
  source: Source,
  options?: ReadOptions,
): AsyncGenerator<AtifRecord, void, undefined>;
export async function* iterRecords(
  source: Source,
  options: ReadOptions = {},
): AsyncGenerator<AtifRecord | UnknownRecord, void, undefined> {
  const { unknown = "skip", onFinding = () => {} } = options;
  const bytes = readBytes(source);
  try {
    const { chunks } = await decompress(bytes);
    const lines = splitLines(chunks, options.limits, () =>
      onFinding({
        rule_id: "reader-stripped-bom",
        severity: "INFO",
        message: "Removed the UTF-8 byte order mark.",
        line: 1,
      }),
    );
    let isFirstRecord = true;
    let schemaVersion: string | undefined;

    for await (const { record, format, line } of parseLines(lines, options.format, onFinding)) {
      if (record.type === "meta") {
        const version = checkMetaPlace(record, format, isFirstRecord, schemaVersion, line);
        schemaVersion = version;
        if (!isFirstRecord) {
          onFinding({
            rule_id: "reader-repeated-meta",
            severity: "INFO",
            message: "Ignored a repeated meta record.",
            line,
          });
          continue;
        }
      } else if (!RECORD_TYPES.has(record.type)) {
        if (unknown === "error") {
          throw new AtifDecodeError(`unknown record type "${record.type}"`, line);
        }
        if (unknown === "skip") {
          onFinding({
            rule_id: "reader-skipped-unknown-record",
            severity: "INFO",
            message: `Skipped a record of the unknown type "${record.type}".`,
            line,
          });
          continue;
        }
      } else if (isFirstRecord && record.type === "event" && format === "v2_events") {
        onFinding({
          rule_id: "reader-headerless-stream",
          severity: "INFO",
          message: "Accepted an events document that has no meta record on line 1.",
          line,
        });
      }
      isFirstRecord = false;
      yield record as unknown as AtifRecord | UnknownRecord;
    }
  } finally {
    await bytes.return();
  }
}

/**
 * Finds the format of a document. It reads the source and does not give the bytes back: to read the
 * records of a stream, call only iterRecords, which finds the format too.
 */
export async function detectFormat(
  source: Source,
  options: DetectOptions = {},
): Promise<DetectedFormat> {
  const bytes = readBytes(source);
  try {
    const { compression, chunks } = await decompress(bytes);
    const lines = splitLines(chunks, options.limits);
    const first = await lines.next();
    if (first.done) throw new AtifDecodeError("the document is empty", 1);
    return { ...(await detectKind(first.value, lines)), compression };
  } finally {
    await bytes.return();
  }
}

/** Parses each line. In an events document, a cut end is a finding and not an error. */
async function* parseLines(
  lines: AsyncGenerator<Line, void, undefined>,
  knownFormat: StreamFormat | undefined,
  onFinding: (finding: Finding) => void,
): AsyncGenerator<{ record: ParsedRecord; format: StreamFormat; line: number }, void, undefined> {
  let format = knownFormat;
  let failure: AtifDecodeError | undefined;
  try {
    for await (const line of lines) {
      // The line with the error was not the last one, so the document is not only cut.
      if (failure !== undefined) throw failure;
      format ??= await detectStreamFormat(line, lines);
      let record: ParsedRecord;
      try {
        record = parseRecord(line, onFinding);
      } catch (error) {
        const canBeCut = error instanceof JsonSyntaxError || !line.isTerminated;
        if (format !== "v2_events" || !canBeCut || !(error instanceof AtifDecodeError)) throw error;
        failure = error;
        continue;
      }
      yield { record, format, line: line.number };
    }
  } catch (error) {
    if (format !== "v2_events" || !(error instanceof TruncatedGzipError)) throw error;
    failure ??= error;
  }
  if (format === undefined) throw new AtifDecodeError("the document is empty", 1);
  if (failure !== undefined) {
    onFinding({
      rule_id: "reader-truncated-tail",
      severity: "WARNING",
      message: `Ignored the cut end of the events document: ${failure.message}`,
      line: failure.line,
    });
  }
}

async function detectStreamFormat(first: Line, rest: AsyncIterable<Line>): Promise<StreamFormat> {
  const { kind } = await detectKind(first, rest);
  if (kind === "v1_trajectory") {
    throw new UnsupportedFormatError("ATIF v1.x documents are not supported");
  }
  return kind;
}

/** Returns the schema version of a meta record, or throws when the record is not allowed here. */
function checkMetaPlace(
  record: ParsedRecord,
  format: StreamFormat,
  isFirstRecord: boolean,
  schemaVersion: string | undefined,
  line: number,
): string {
  const meta = checkMeta(record, line);
  const documentType = format === "v2_events" ? "events" : "trajectories";
  if (meta.document_type !== documentType) {
    const actual = JSON.stringify(meta.document_type);
    throw new AtifDecodeError(`expected document_type "${documentType}", got ${actual}`, line);
  }
  if (!isFirstRecord && format === "v2_trajectories") {
    throw new AtifDecodeError("a second meta record is not allowed", line);
  }
  if (schemaVersion !== undefined && schemaVersion !== meta.schema_version) {
    throw new AtifDecodeError(
      `schema_version ${meta.schema_version} differs from ${schemaVersion}`,
      line,
    );
  }
  return meta.schema_version;
}

/** The 4 steps of "Format detection" in spec/v2.0/references/v1-migration.md. */
async function detectKind(
  first: Line,
  rest: AsyncIterable<Line>,
): Promise<Omit<DetectedFormat, "compression">> {
  const value = await parseStart(first, rest);
  if (isObject(value)) {
    if (value.type === "meta") {
      const { document_type: documentType, schema_version: schemaVersion } = checkMeta(
        value,
        first.number,
      );
      if (documentType !== "events" && documentType !== "trajectories") {
        throw new UnsupportedFormatError(
          `Unsupported document_type ${JSON.stringify(documentType)}: expected "events" or "trajectories"`,
        );
      }
      return { kind: `v2_${documentType}`, schemaVersion, isHeaderless: false };
    }
    if (isV1(value)) return describeV1(value);
    if (value.type === "event") return { kind: "v2_events", isHeaderless: true };
    if ("steps" in value || "agent" in value) return describeV1(value);
  }
  throw new UnsupportedFormatError("The input is not an ATIF document");
}

/** Parses line 1, or the full input when it can be one JSON object on many lines (ATIF v1.x). */
async function parseStart(first: Line, rest: AsyncIterable<Line>): Promise<unknown> {
  try {
    return parseJson(first.bytes, first.number).value;
  } catch (error) {
    if (!(error instanceof JsonSyntaxError) || !startsWithBrace(first)) throw error;
    const newline = new Uint8Array([0x0a]);
    const parts = [first.bytes];
    for await (const line of rest) {
      // Line 2 is a record: line 1 is damaged, so do not read a long or live stream to its end.
      if (parts.length === 1 && isJsonObject(line)) throw error;
      parts.push(newline, line.bytes);
    }
    const length = parts.reduce((sum, part) => sum + part.length, 0);
    const { value } = parseJson(concat(parts, length), first.number);
    if (isObject(value) && (value.type === "meta" || value.type === "event")) {
      throw new UnsupportedFormatError(NOT_ONE_LINE);
    }
    return value;
  }
}

function startsWithBrace({ bytes }: Line): boolean {
  return bytes.find((byte) => byte !== 0x20 && byte !== 0x09) === 0x7b;
}

function isJsonObject(line: Line): boolean {
  try {
    return isObject(parseJson(line.bytes, line.number).value);
  } catch (error) {
    if (error instanceof AtifDecodeError) return false;
    throw error;
  }
}

function isV1(value: JsonObject): boolean {
  return typeof value.schema_version === "string" && value.schema_version.startsWith("ATIF-v1");
}

function describeV1(value: JsonObject): Omit<DetectedFormat, "compression"> {
  const version = value.schema_version;
  if (typeof version !== "string") return { kind: "v1_trajectory", isHeaderless: false };
  if (V2_VERSION.test(version)) throw new UnsupportedFormatError(NOT_ONE_LINE);
  if (!isV1(value)) throw new UnsupportedVersionError(version);
  return { kind: "v1_trajectory", schemaVersion: version, isHeaderless: false };
}

function parseRecord(line: Line, onFinding: (finding: Finding) => void): ParsedRecord {
  const { value, hasReplacedSurrogate } = parseJson(line.bytes, line.number);
  if (!isObject(value)) throw new AtifDecodeError("a record must be a JSON object", line.number);
  if (typeof value.type !== "string" || value.type === "") {
    throw new AtifDecodeError("a record must have a type", line.number);
  }
  if (value.type === "meta") checkMeta(value, line.number);
  if (RECORD_TYPES.has(value.type)) normalizeNumbers(value, line.number);
  if (hasReplacedSurrogate) {
    onFinding({
      rule_id: "reader-replaced-surrogate",
      severity: "WARNING",
      message: "Replaced lone UTF-16 surrogates with U+FFFD.",
      line: line.number,
    });
  }
  return value as ParsedRecord;
}

function checkMeta(record: JsonObject, line: number): JsonObject & { schema_version: string } {
  const { meta } = record;
  if (!isObject(meta)) throw new AtifDecodeError("a meta record must have a meta object", line);
  if (typeof meta.schema_version !== "string") {
    throw new AtifDecodeError("meta.schema_version must be a string", line);
  }
  if (!V2_VERSION.test(meta.schema_version)) throw new UnsupportedVersionError(meta.schema_version);
  return meta as JsonObject & { schema_version: string };
}

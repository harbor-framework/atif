import { AtifDecodeError, LimitExceededError, UnsupportedFormatError } from "../errors.ts";
import type { Finding } from "../findings.ts";
import { isObject, type JsonObject, parseJson } from "../json.ts";
import {
  concat,
  decompress,
  type Line,
  type ReadLimits,
  readBytes,
  type Source,
  splitLines,
} from "../lines.ts";
import { EventsRules } from "./events.ts";
import { checkRecord, isSchemaVersion, type Report } from "./record-rules.ts";
import { TrajectoriesRules } from "./trajectories.ts";

export * from "../errors.ts";
export type { Finding, Severity } from "../findings.ts";
export type { JsonSchema } from "../generated/schemas.ts";
export {
  atifRecordSchema,
  canonicalActionsSchema,
  commonDefsSchema,
} from "../generated/schemas.ts";
export type { ReadLimits, Source } from "../lines.ts";

export interface ValidateOptions {
  limits?: ReadLimits;
  /** More findings than this are a LimitExceededError. The default is 100,000. */
  maxFindings?: number;
}

type DocumentType = "events" | "trajectories";

type ParsedLine = { value: unknown } | { error: string };

const BODY_TYPES: { [type in DocumentType]: string[] } = {
  events: ["event", "extension"],
  trajectories: ["session", "trajectory", "step", "extension"],
};
const RECORD_TYPES = new Set(["meta", ...BODY_TYPES.events, ...BODY_TYPES.trajectories]);

/**
 * Finds all errors of an ATIF v2 document, and names each one with a rule of
 * conformance/rules.json. A document is valid when no finding has the severity "ERROR".
 *
 * The check is strict: it does not accept what the reader repairs. It throws only when it cannot
 * read the source: a limit, a damaged gzip stream, or a document that is not ATIF v2.
 */
export async function validate(source: Source, options: ValidateOptions = {}): Promise<Finding[]> {
  const { maxFindings = 100_000 } = options;
  if (!(maxFindings > 0)) {
    throw new RangeError(`maxFindings must be more than 0, got ${maxFindings}`);
  }
  const findings: Finding[] = [];
  const report = (finding: Finding) => {
    if (findings.length >= maxFindings) {
      const place = finding.line === undefined ? "" : `line ${finding.line}: `;
      throw new LimitExceededError(`${place}more than ${maxFindings} findings`);
    }
    findings.push(finding);
  };
  const bytes = readBytes(source);
  try {
    const { chunks } = await decompress(bytes);
    await checkLines(splitLines(chunks, options.limits), report);
  } finally {
    await bytes.return();
  }
  return findings.sort(compareFindings);
}

async function checkLines(
  lines: AsyncGenerator<Line, void, undefined>,
  report: Report,
): Promise<void> {
  const first = await lines.next();
  if (first.done) {
    report(framingError("The document is empty."));
    return;
  }
  const head = [first.value];
  const parsed = parseLine(first.value);
  if ("value" in parsed) {
    if (isV1(parsed.value)) throw unsupportedV1();
  } else if (isStartOfJson(first.value)) {
    // One JSON value on many lines, or a stream with an error on line 1?
    const second = await lines.next();
    if (!second.done) head.push(second.value);
    if (second.done || !isRecord(parseLine(second.value))) {
      const whole = await parseWhole(head, lines);
      if ("error" in whole) {
        report({ rule_id: "invalid-json", severity: "ERROR", message: parsed.error, line: 1 });
        return;
      }
      if (isV1(whole.value)) throw unsupportedV1();
      report(framingError("An ATIF v2 document must have one record on each line."));
      return;
    }
  }

  const document = new DocumentRules(report);
  for (const line of head) document.check(line);
  for await (const line of lines) document.check(line);
  document.finish();
}

/** The rules about the kind of a document. It gives each record to the rules that apply to it. */
class DocumentRules {
  readonly #report: Report;
  #isFirst = true;
  #hasMeta = false;
  #isNewerMinor = false;
  #type: DocumentType | undefined;
  #rules: EventsRules | TrajectoriesRules | undefined;

  constructor(report: Report) {
    this.#report = report;
  }

  check(line: Line): void {
    const parsed = parseLine(line);
    const isFirst = this.#isFirst;
    this.#isFirst = false;
    if ("error" in parsed) {
      this.#add("invalid-json", parsed.error, line.number);
    } else if (!isObject(parsed.value)) {
      this.#report(framingError("A record must be a JSON object.", line.number));
    } else {
      this.#checkRecord(parsed.value, line.number, isFirst);
    }
  }

  /** Reports the errors that show only at the end of the document. */
  finish(): void {
    this.#rules?.finish();
  }

  #checkRecord(record: JsonObject, line: number, isFirst: boolean): void {
    const { type } = record;
    if (isFirst && type !== "meta") {
      this.#add("invalid-meta-header", "The first record must be a meta record.", line, "type");
    }
    if (typeof type !== "string") {
      this.#add("schema-violation", "A record must have a type, which is a string.", line, "type");
      return;
    }
    if (!RECORD_TYPES.has(type)) {
      this.#report({
        rule_id: "invalid-record-type",
        severity: this.#isNewerMinor ? "INFO" : "ERROR",
        message: `Unknown record type ${JSON.stringify(type)}.`,
        line,
        field_path: "type",
      });
      return;
    }
    if (type === "meta") {
      this.#checkMeta(record.meta, line, isFirst);
    } else {
      // Without a correct meta record, the first record of a clear type decides.
      if (this.#type === undefined) this.#setType(findDocumentType(type));
      if (this.#type !== undefined && !BODY_TYPES[this.#type].includes(type)) {
        const message = `A document of the type "${this.#type}" must not have a "${type}" record.`;
        this.#add("invalid-record-type", message, line, "type");
      }
    }
    checkRecord(record, line, this.#isNewerMinor, this.#report);
    this.#rules?.check(record, line);
  }

  #setType(type: DocumentType | undefined): void {
    this.#type = type;
    if (type === "events") this.#rules = new EventsRules(this.#report);
    if (type === "trajectories") this.#rules = new TrajectoriesRules(this.#report);
  }

  #checkMeta(meta: unknown, line: number, isFirst: boolean): void {
    if (!isFirst) {
      const message = "A meta record must be the first record, and there must be only one.";
      this.#add("invalid-meta-header", message, line, "type");
    }
    if ((isFirst || (!this.#hasMeta && this.#type === undefined)) && isObject(meta)) {
      const { schema_version: version, document_type: type } = meta;
      this.#isNewerMinor = isSchemaVersion(version) && version !== "ATIF-v2.0";
      if (type === "events" || type === "trajectories") this.#setType(type);
    }
    this.#hasMeta = true;
  }

  #add(rule_id: string, message: string, line: number, field_path?: string): void {
    this.#report({
      rule_id,
      severity: "ERROR",
      message,
      line,
      ...(field_path !== undefined && { field_path }),
    });
  }
}

function findDocumentType(recordType: string): DocumentType | undefined {
  if (recordType === "extension") return undefined;
  return recordType === "event" ? "events" : "trajectories";
}

function parseLine(line: Line): ParsedLine {
  try {
    return parseJson(line.bytes, line.number);
  } catch (error) {
    if (!(error instanceof AtifDecodeError)) throw error;
    return { error: error.message.replace(/^line \d+: /, "") };
  }
}

async function parseWhole(head: Line[], rest: AsyncIterable<Line>): Promise<ParsedLine> {
  const newline = new Uint8Array([0x0a]);
  const parts = head.flatMap(({ bytes }) => [bytes, newline]);
  for await (const { bytes } of rest) parts.push(bytes, newline);
  const length = parts.reduce((sum, part) => sum + part.length, 0);
  return parseLine({ number: 1, bytes: concat(parts, length), isTerminated: true });
}

function isStartOfJson({ bytes }: Line): boolean {
  const start = bytes.find((byte) => byte !== 0x20 && byte !== 0x09);
  return start === 0x7b || start === 0x5b;
}

function isRecord(parsed: ParsedLine): boolean {
  return (
    "value" in parsed && isObject(parsed.value) && RECORD_TYPES.has(parsed.value.type as string)
  );
}

function isV1(value: unknown): boolean {
  if (!isObject(value) || value.type === "meta") return false;
  const { schema_version: version } = value;
  if (typeof version === "string" && version.startsWith("ATIF-v1")) return true;
  return (value.type ?? null) === null && ("steps" in value || "agent" in value);
}

function unsupportedV1(): UnsupportedFormatError {
  return new UnsupportedFormatError("ATIF v1.x documents are not supported");
}

function framingError(message: string, line = 1): Finding {
  return { rule_id: "invalid-document-framing", severity: "ERROR", message, line };
}

/** By line, and then in a fixed order. */
function compareFindings(a: Finding, b: Finding): number {
  return (
    (a.line ?? Number.POSITIVE_INFINITY) - (b.line ?? Number.POSITIVE_INFINITY) ||
    compareText(a.rule_id, b.rule_id) ||
    compareText(a.field_path ?? "", b.field_path ?? "") ||
    compareText(a.message, b.message)
  );
}

function compareText(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

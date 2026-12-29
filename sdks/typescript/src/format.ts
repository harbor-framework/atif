import { AtifDecodeError } from "./errors.ts";
import { isObject, JsonSyntaxError, parseJson } from "./json.ts";
import { ByteBuffer, type Line } from "./lines.ts";

/** What the start of a document shows. */
interface DocumentStart {
  /** The value of line 1, or of the full document. */
  value?: unknown;
  /** Line 1 is damaged, and the full document is not one JSON value. */
  error?: AtifDecodeError;
  /** The document has one JSON value (or a part of it) on many lines, as ATIF v1.x permits. */
  isSpread: boolean;
  /** The line after line 1, when this function had to read it and `isSpread` is false. */
  next?: Line;
}

export const RECORD_TYPES = new Set([
  "meta",
  "event",
  "session",
  "trajectory",
  "step",
  "extension",
]);

const V2_VERSION = /^ATIF-v2\.(?:0|[1-9]\d*)$/;
const LF = Uint8Array.of(0x0a);

/** Parses line 1, or the full document when line 1 is only the start of a JSON value. */
export async function parseStart(first: Line, rest: AsyncGenerator<Line>): Promise<DocumentStart> {
  const parsed = parseLine(first);
  const { error } = parsed;
  // Only a syntax error can mean that the value goes on in the next line.
  if (!(error instanceof JsonSyntaxError)) return { ...parsed, isSpread: false };
  const start = first.bytes.find((byte) => byte !== 0x20 && byte !== 0x09);
  if (start !== 0x7b && start !== 0x5b) return { error, isSpread: false };

  let line = await rest.next();
  // Line 2 is a record: line 1 is damaged, so do not read a long or live stream to its end.
  if (!line.done && isRecord(parseLine(line.value).value)) {
    return { error, isSpread: false, next: line.value };
  }
  const text = new ByteBuffer();
  text.append(first.bytes);
  for (; !line.done; line = await rest.next()) {
    text.append(LF);
    text.append(line.value.bytes);
  }
  const whole = parseLine({ ...first, bytes: text.take() });
  return whole.error ? { error, isSpread: true } : { value: whole.value, isSpread: true };
}

export function parseLine(line: Line): { value?: unknown; error?: AtifDecodeError } {
  try {
    return parseJson(line.bytes, line.number);
  } catch (error) {
    if (error instanceof AtifDecodeError) return { error };
    throw error;
  }
}

/** True for an ATIF v1.x document, which is one JSON object with no type. */
export function isV1(value: unknown): boolean {
  if (!isObject(value) || value.type === "meta") return false;
  const { schema_version: version, type } = value;
  if (typeof version === "string") return version.startsWith("ATIF-v1");
  return (type ?? null) === null && ("steps" in value || "agent" in value);
}

export function isV2Version(value: unknown): value is string {
  return typeof value === "string" && V2_VERSION.test(value);
}

function isRecord(value: unknown): boolean {
  return isObject(value) && RECORD_TYPES.has(value.type as string);
}

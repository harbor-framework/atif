import { AtifDecodeError } from "./errors.ts";
import { NUMBER_FIELDS } from "./generated/number-fields.ts";

export type JsonObject = { [key: string]: unknown };

/** The line is not JSON, or not UTF-8. A cut last line gives this error too. */
export class JsonSyntaxError extends AtifDecodeError {}

interface NumberField {
  name: string;
  /** "int32", "int64", "double" or the name of a message. */
  type: string;
  container: "" | "[]" | "{}";
}

const MESSAGES = new Map(
  Object.entries(NUMBER_FIELDS).map(([message, fields]) => [
    message,
    Object.entries(fields).map(([name, type]): NumberField => {
      const container = type.endsWith("[]") ? "[]" : type.endsWith("{}") ? "{}" : "";
      return { name, type: type.slice(0, type.length - container.length), container };
    }),
  ]),
);

// JSON.parse can change a number of this form: 16 or more digits, or an exponent of 3 or more digits.
const RISKY_NUMBER = /[:,[\s]-?(?:\d{16}|\d[\d.]*[eE]\+?\d{3})/;
const INTEGER = /^-?\d+$/;
// The conversion of a very long integer blocks the thread for seconds. Python has the same limit.
const MAX_INTEGER_DIGITS = 4300;
const DECIMAL_STRING = /^(?:0|-?[1-9]\d*)$/;
const SURROGATE_ESCAPE = /\\u[dD][89a-fA-F]/;

const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

/** Parses one line. An integer that a number cannot hold becomes a BigInt with the same digits. */
export function parseJson(
  bytes: Uint8Array,
  line: number,
): { value: unknown; hasReplacedSurrogate: boolean } {
  let text: string;
  let value: unknown;
  try {
    text = decoder.decode(bytes);
  } catch (error) {
    throw new JsonSyntaxError("invalid UTF-8", line, { cause: error });
  }
  try {
    // The reviver makes the parse some times slower, so use it only when it can matter.
    value = RISKY_NUMBER.test(text) ? JSON.parse(text, reviveNumber) : JSON.parse(text);
    if (!SURROGATE_ESCAPE.test(text)) return { value, hasReplacedSurrogate: false };
    return replaceLoneSurrogates(value);
  } catch (error) {
    if (error instanceof SyntaxError) {
      throw new JsonSyntaxError(`invalid JSON: ${error.message}`, line, { cause: error });
    }
    if (error instanceof RangeError) {
      throw new AtifDecodeError(`invalid JSON: ${error.message}`, line, { cause: error });
    }
    throw error;
  }
}

/**
 * Makes each typed number field of a record a number. Protobuf encoders write int64 as a decimal
 * string. Free-form JSON does not change. An integer that a number cannot hold is an error.
 */
export function normalizeNumbers(record: JsonObject, line: number): void {
  normalizeMessage(record, "AtifRecord", [], line);
}

export function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function reviveNumber(_key: string, value: unknown, context?: { source?: string }): unknown {
  if (typeof value !== "number" || Number.isSafeInteger(value)) return value;
  const source = context?.source;
  if (source === undefined) {
    throw new RangeError("this JavaScript engine does not give the digits of large numbers");
  }
  if (INTEGER.test(source)) {
    if (source.length - (value < 0 ? 1 : 0) > MAX_INTEGER_DIGITS) {
      throw new RangeError(`an integer has more than ${MAX_INTEGER_DIGITS} digits`);
    }
    return BigInt(source);
  }
  if (!Number.isFinite(value))
    throw new RangeError(`the number ${source.slice(0, 100)} is too large`);
  return value;
}

function normalizeMessage(value: unknown, message: string, path: string[], line: number): void {
  if (!isObject(value)) return;
  for (const field of MESSAGES.get(message) ?? []) {
    const child = value[field.name];
    if (child === undefined) continue;
    path.push(field.name);
    if (field.container === "") {
      value[field.name] = normalizeValue(child, field.type, path, line);
    } else if (field.container === "[]" ? Array.isArray(child) : isObject(child)) {
      const items = child as JsonObject;
      for (const key of Object.keys(items)) {
        path.push(key);
        const item = normalizeValue(items[key], field.type, path, line);
        // Only an array has items that change. An assignment to a "__proto__" key is not safe.
        if (item !== items[key]) items[key] = item;
        path.pop();
      }
    }
    path.pop();
  }
}

function normalizeValue(value: unknown, type: string, path: string[], line: number): unknown {
  if (type === "double") return typeof value === "bigint" ? Number(value) : value;
  if (type !== "int32" && type !== "int64") {
    normalizeMessage(value, type, path, line);
    return value;
  }
  const isInteger =
    typeof value === "bigint" ||
    Number.isInteger(value) ||
    (typeof value === "string" && DECIMAL_STRING.test(value));
  if (!isInteger) return value;
  const number = Number(value);
  if (!Number.isSafeInteger(number)) {
    throw new AtifDecodeError(`${path.join(".")}: the integer ${value} is too large`, line);
  }
  return number;
}

/** Replaces each lone surrogate with U+FFFD. */
function replaceLoneSurrogates(root: unknown): { value: unknown; hasReplacedSurrogate: boolean } {
  let hasReplacedSurrogate = false;
  const fix = (text: string): string => {
    if (text.isWellFormed()) return text;
    hasReplacedSurrogate = true;
    return text.toWellFormed();
  };
  const visit = (value: unknown): unknown => {
    if (typeof value === "string") return fix(value);
    if (Array.isArray(value)) return value.map(visit);
    if (!isObject(value)) return value;
    // Object.fromEntries defines the keys. An assignment to a "__proto__" key does not.
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [fix(key), visit(item)]));
  };
  return { value: visit(root), hasReplacedSurrogate };
}

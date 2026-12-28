export interface Timestamp {
  /** Whole seconds from 1970-01-01T00:00:00Z. */
  seconds: number;
  /** The digits after the decimal point, without zeros at the end. */
  fraction: string;
}

const RFC_3339 =
  /^(\d{4}-\d\d-(\d\d))[Tt]([01]\d|2[0-3]):([0-5]\d):([0-5]\d|60)(?:\.(\d+))?(?:[Zz]|([+-])([01]\d|2[0-3]):([0-5]\d))$/;
const MINUTE = 60;
const DAY = 24 * 60 * MINUTE;

/** Parses an RFC 3339 timestamp. It does not round the fraction, as Date does. */
export function parseTimestamp(text: string): Timestamp | undefined {
  const match = RFC_3339.exec(text);
  if (match === null) return undefined;
  const [, date, day, hour, minute, second, fraction = "", sign, offsetHour, offsetMinute] = match;
  const midnight = new Date(`${date}T00:00:00Z`);
  // Date turns February 30 into March 2.
  if (midnight.getUTCDate() !== Number(day)) return undefined;

  const offset = (Number(offsetHour ?? 0) * 60 + Number(offsetMinute ?? 0)) * MINUTE;
  const seconds =
    midnight.getTime() / 1000 +
    (Number(hour) * 60 + Number(minute)) * MINUTE +
    Number(second) -
    (sign === "-" ? -offset : offset);
  // A leap second is the last second of a day in UTC.
  if (second === "60" && seconds % DAY !== 0) return undefined;
  return { seconds, fraction: /^\d*[1-9]/.exec(fraction)?.[0] ?? "" };
}

/** True when both texts are timestamps and the first one is later. */
export function isAfter(first: unknown, second: unknown): boolean {
  if (typeof first !== "string" || typeof second !== "string") return false;
  const a = parseTimestamp(first);
  const b = parseTimestamp(second);
  if (a === undefined || b === undefined) return false;
  return a.seconds === b.seconds ? a.fraction > b.fraction : a.seconds > b.seconds;
}

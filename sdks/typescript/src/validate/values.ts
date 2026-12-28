import { isObject } from "../json.ts";

/** Returns a non-empty string, or undefined. */
export function getId(value: unknown): string | undefined {
  return typeof value === "string" && value !== "" ? value : undefined;
}

/**
 * Returns an integer with the digits of the document, or undefined.
 * A number above 2^53 that is not a BigInt had an exponent or a decimal point: it is not exact.
 */
export function getInteger(value: unknown): number | bigint | undefined {
  return typeof value === "bigint" || Number.isSafeInteger(value)
    ? (value as number | bigint)
    : undefined;
}

/** Yields the action_id of each action or content part that has one. */
export function* findActionIds(items: unknown): Iterable<[index: number, actionId: string]> {
  if (!Array.isArray(items)) return;
  for (const [index, item] of items.entries()) {
    const actionId = isObject(item) ? getId(item.action_id) : undefined;
    if (actionId !== undefined) yield [index, actionId];
  }
}

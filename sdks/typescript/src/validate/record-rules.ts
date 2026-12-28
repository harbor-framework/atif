import type { Finding, Severity } from "../findings.ts";
import { isV2Version } from "../format.ts";
import { NUMBER_FIELDS } from "../generated/number-fields.ts";
import { isObject, type JsonObject, show } from "../json.ts";
import { checkSchema, getChild, getDefinition, type JsonSchema, type Place } from "./schema.ts";
import { isAfter } from "./timestamp.ts";
import { getId, getInteger } from "./values.ts";

export type Report = (finding: Finding) => void;

type Problem = [rule: string, message: string, place: Place, severity?: Severity];

/** The other integer fields are int64. No field name has two widths: a test checks this. */
const INT32_FIELDS = new Set(
  Object.values(NUMBER_FIELDS).flatMap((fields) =>
    Object.keys(fields).filter((field) => fields[field]?.startsWith("int32")),
  ),
);
const INT32_LIMIT = 2n ** 31n;
const INT64_LIMIT = 2n ** 63n;

/** A reverse DNS name, or a URI (RFC 3986). With one expression, a very long name fills the stack. */
const NAMESPACES = [
  { start: /^[A-Za-z][A-Za-z0-9-]*\./, wrong: /[^\w.-]|\.(?![A-Za-z0-9])/ },
  {
    start: /^[A-Za-z][A-Za-z0-9+.-]*:[^#]/,
    wrong: /[^\w.~:/?#[\]@!$&'()*+,;=%-]|%(?![0-9A-Fa-f]{2})|#.*[#[\]]/,
  },
];

/** The identifiers in the envelope of each record: a missing one has a rule of its own. */
const ENVELOPE_IDS: { [definition: string]: string[] } = {
  EventRecord: ["session_id", "trajectory_id"],
  SessionRecord: ["session_id"],
  TrajectoryRecord: ["trajectory_id"],
  ManifestTrajectoryRecord: ["trajectory_id"],
  StepRecord: ["trajectory_id"],
};

const EVENT_PAYLOADS = ["session", "trajectory", "step", "action"];
const CONTENT_PAYLOADS: { [type: string]: string } = {
  text: "text",
  reasoning: "reasoning",
  data: "data",
  image: "source",
  audio: "source",
  video: "source",
  document: "source",
  action: "action_id",
};
const MEDIA_TYPES = ["image", "audio", "video"];
const CANONICAL_TYPES = getDefinition("CanonicalActionType").enum as string[];
const MAX_CANONICAL_DEPTH = 64;
const MAX_KEY_LENGTH = 100;

/**
 * Finds the errors that one record shows by itself.
 *
 * The schemas find most of them. The object rules add what the schemas do not say, and they replace
 * oneOf and dependentRequired, which do not say what is wrong.
 *
 * @param isNewerMinor The document has a minor version above 2.0, so it can have unknown names.
 */
export function checkRecord(
  record: JsonObject,
  line: number,
  isNewerMinor: boolean,
  report: Report,
): void {
  const add = (problem: Problem | undefined) => {
    if (problem === undefined) return;
    const [rule_id, message, place, severity = "ERROR"] = problem;
    const field_path = getPath(place);
    report({
      rule_id,
      severity,
      message,
      line,
      ...findIds(place),
      ...(field_path !== "" && { field_path }),
    });
  };
  checkSchema(record, {
    onError: (place, keyword, schema, key) =>
      add(describeError(place, keyword, schema, key, isNewerMinor)),
    onInteger: (place, value) => add(checkInteger(place, value)),
    onObject: (place, value) => {
      if (place.key === "multi" && getDepth(place) > MAX_CANONICAL_DEPTH) {
        const limit = `${MAX_CANONICAL_DEPTH} levels`;
        add(["invalid-json", `Canonical actions are nested deeper than ${limit}.`, place]);
        return false;
      }
      for (const problem of checkObject(place, value, isNewerMinor)) add(problem);
      return true;
    },
  });
}

/** Turns an error of the schemas into a finding. Undefined: an object rule reports it. */
function describeError(
  place: Place,
  keyword: string,
  schema: JsonSchema,
  key: string,
  isNewerMinor: boolean,
): Problem | undefined {
  const { definition, value } = place;
  switch (keyword) {
    case "oneOf":
    case "dependentRequired":
    case "propertyNames":
      return undefined;
    case "additionalProperties": {
      const severity = isNewerMinor ? "INFO" : "ERROR";
      return ["unknown-field", `Unknown field for ${definition}.`, getChild(place, key), severity];
    }
    case "required":
      return [getMissingRule(definition, key), "This field is required.", getChild(place, key)];
    case "not": {
      // The only "not" outside a oneOf.
      const message = "A session event must not have a trajectory_id.";
      return ["invalid-envelope-id", message, getChild(place, "trajectory_id")];
    }
    case "enum": {
      const severity = isNewerMinor && definition !== "DocumentType" ? "INFO" : "ERROR";
      const message = `${show(value)} is not one of: ${schema.enum?.join(", ")}.`;
      return ["unknown-enum-value", message, place, severity];
    }
    case "const":
      if (definition !== "DocumentMeta") {
        return ["schema-violation", `Expected ${show(schema.const)}, got ${show(value)}.`, place];
      }
      if (isV2Version(value)) return undefined;
      return ["invalid-schema-version", `Expected "ATIF-v2.<minor>", got ${show(value)}.`, place];
    case "pattern": {
      const expected = '"urn:sha256:" and 64 lowercase hexadecimal digits';
      return ["invalid-sha256-urn", `Expected ${expected}, got ${show(value)}.`, place];
    }
    case "type":
      return ["schema-violation", `Expected ${schema.type}, got ${getTypeName(value)}.`, place];
    case "format":
      return ["schema-violation", `${show(value)} is not an RFC 3339 timestamp.`, place];
    case "anyOf":
      return ["schema-violation", `${definition} must have a digest or a uri.`, place];
    case "minimum":
    case "maximum":
      // checkInteger reports a number that is not exact.
      if (schema.type === "integer" && getInteger(value) === undefined) return undefined;
      return ["schema-violation", `${show(value)} is not ${describeRange(schema)}.`, place];
    default:
      return ["schema-violation", "The value must not be empty.", place];
  }
}

function getMissingRule(definition: string, key: string): string {
  if (definition === "DocumentMeta" && key === "schema_version") return "invalid-schema-version";
  if (ENVELOPE_IDS[definition]?.includes(key)) return "invalid-envelope-id";
  if (definition === "ContentPart" || definition === "OutputContentPart") {
    return "invalid-content-part";
  }
  if (definition.startsWith("Canonical") && definition !== "CanonicalMcpProvenance") {
    return "invalid-canonical-action";
  }
  return "schema-violation";
}

function checkInteger(place: Place, value: number | bigint): Problem | undefined {
  // The field of an item is the field of its array.
  const field = typeof place.key === "string" ? place.key : place.parent?.key;
  const isExact = getInteger(value) !== undefined;
  const isInt32 = isExact && INT32_FIELDS.has(field as string);
  const limit = isInt32 ? INT32_LIMIT : INT64_LIMIT;
  if (value < -limit || value >= limit) {
    const type = isInt32 ? "int32" : "int64";
    return ["integer-out-of-range", `${show(value)} is out of the range of ${type}.`, place];
  }
  if (isExact) return undefined;
  return ["schema-violation", `${value} is above 2^53 and has no exact digits.`, place];
}

function checkObject(place: Place, value: JsonObject, isNewerMinor: boolean): Iterable<Problem> {
  switch (place.definition) {
    case "TrajectoryEvent":
      return checkEvent(place, value, isNewerMinor);
    case "ContentPartBase":
    case "OutputContentPartBase":
      return checkContentPart(place, value, isNewerMinor);
    case "CanonicalVariantUnion":
      return checkCanonicalAction(place, value, isNewerMinor);
    case "StepMetrics":
    case "GranularTokenUsage":
      return checkTokens(place, value, "");
    case "FinalMetrics":
      return checkTokens(place, value, "total_");
    case "Extensions":
      return Object.keys(value).flatMap((name) => checkNamespace(name, getChild(place, name)));
    case "ExtensionPayload":
      return checkNamespace(value.namespace, getChild(place, "namespace"));
    case "TrajectoryProperties":
    case "ManifestTrajectory":
    case "TrajectoryPatch":
      return [...checkEnvironments(getChild(place, "environments")), ...checkTimes(place, value)];
    case "Session":
    case "Step":
    case "StepEvent":
    case "Action":
    case "ActionEvent":
      return checkTimes(place, value);
    default:
      return [];
  }
}

function* checkEvent(place: Place, event: JsonObject, isNewerMinor: boolean): Iterable<Problem> {
  const payloads = EVENT_PAYLOADS.filter((key) => Object.hasOwn(event, key));
  const hasBranch = Object.hasOwn(event, "branch");
  if (payloads.length === 0 && !hasBranch) {
    const message = `An event must have one of: ${EVENT_PAYLOADS.join(", ")}, branch.`;
    yield ["schema-violation", message, place, getEmptySeverity(place, event, isNewerMinor)];
  }
  if (payloads.length > 1) {
    const message = `An event must have one payload, got: ${payloads.join(", ")}.`;
    yield ["schema-violation", message, place];
  }
  if (hasBranch && payloads.some((key) => key !== "step")) {
    const message = "A branch must be alone or together with a step.";
    yield ["invalid-branch", message, getChild(place, "branch")];
  }
}

function* checkContentPart(
  place: Place,
  part: JsonObject,
  isNewerMinor: boolean,
): Iterable<Problem> {
  const rule = "invalid-content-part";
  const known = getDefinition(place.definition).properties ?? {};
  const allowed = [...new Set(Object.values(CONTENT_PAYLOADS))].filter((key) => key in known);
  const [payload, ...others] = allowed.filter((key) => Object.hasOwn(part, key));
  if (payload === undefined) {
    const message = `A content part must have one of: ${allowed.join(", ")}.`;
    yield [rule, message, place, getEmptySeverity(place, part, isNewerMinor)];
    return;
  }
  if (others.length > 0) {
    const all = [payload, ...others].join(", ");
    yield [rule, `A content part must have one payload, got: ${all}.`, place];
    return;
  }
  const { type, source } = part;
  if (typeof type !== "string" || !Object.hasOwn(CONTENT_PAYLOADS, type)) return;
  const expected = CONTENT_PAYLOADS[type] as string;
  // The enum of the type reports a type that is not allowed here.
  if (!allowed.includes(expected)) return;
  if (expected !== payload) {
    const message = `A content part of the type "${type}" must have ${expected}, got ${payload}.`;
    yield [rule, message, getChild(place, "type")];
  } else if (MEDIA_TYPES.includes(type) && isObject(source)) {
    const mediaType = getId(source.media_type);
    if (mediaType !== undefined && !mediaType.toLowerCase().startsWith(`${type}/`)) {
      const message = `Expected a media type that starts with "${type}/", got ${show(mediaType)}.`;
      yield [rule, message, getChild(getChild(place, "source"), "media_type")];
    }
  }
}

function* checkCanonicalAction(
  place: Place,
  action: JsonObject,
  isNewerMinor: boolean,
): Iterable<Problem> {
  const rule = "invalid-canonical-action";
  const variants = CANONICAL_TYPES.filter(
    (type) => type !== "mcp_tool" && Object.hasOwn(action, type),
  );
  if (variants.length > 1) {
    yield [rule, `A canonical action must have one variant, got: ${variants.join(", ")}.`, place];
    return;
  }
  if (variants.length === 0 && !Object.hasOwn(action, "mcp")) {
    const canonical = { ...place, definition: "CanonicalAction" };
    const severity = getEmptySeverity(canonical, action, isNewerMinor);
    yield [rule, "A canonical action must have a variant or mcp.", place, severity];
    return;
  }
  const { type } = action;
  const expected = variants[0] ?? "mcp_tool";
  if (CANONICAL_TYPES.includes(type as string) && type !== expected) {
    yield [rule, `Expected the type "${expected}", got ${show(type)}.`, getChild(place, "type")];
  }
}

/** The input tokens include the cache tokens, and the output tokens include the reasoning tokens. */
function* checkTokens(place: Place, metrics: JsonObject, prefix: string): Iterable<Problem> {
  const cacheTokens = [`${prefix}cache_read_tokens`, `${prefix}cache_write_tokens`];
  yield* checkTotal(place, metrics, `${prefix}input_tokens`, cacheTokens);
  yield* checkTotal(place, metrics, `${prefix}output_tokens`, [`${prefix}reasoning_tokens`]);
}

function* checkTotal(
  place: Place,
  metrics: JsonObject,
  total: string,
  parts: string[],
): Iterable<Problem> {
  // The type check reports a null.
  const present = parts.filter((name) => (metrics[name] ?? null) !== null);
  if (present.length === 0) return;
  const rule = "non-inclusive-tokens";
  if ((metrics[total] ?? null) === null) {
    yield [rule, `${total} is required with ${present.join(", ")}.`, getChild(place, total)];
    return;
  }
  const count = getInteger(metrics[total]);
  if (count === undefined || count < 0) return;
  let sum = 0n;
  for (const name of present) {
    const part = getInteger(metrics[name]);
    if (part !== undefined && part > 0) sum += BigInt(part);
  }
  if (count < sum) {
    const included = `${present.join(" + ")} (${show(sum)})`;
    const message = `${total} (${show(count)}) must include ${included}.`;
    yield [rule, message, getChild(place, total)];
  }
}

function checkNamespace(name: unknown, place: Place): Problem[] {
  // The schema reports a name that is not a string.
  if (typeof name !== "string") return [];
  if (NAMESPACES.some(({ start, wrong }) => start.test(name) && !wrong.test(name))) return [];
  const message = `${show(name)} must be a reverse DNS name ("com.example.ext") or a URI.`;
  return [["schema-violation", message, place]];
}

function* checkEnvironments(place: Place): Iterable<Problem> {
  const environments = place.value;
  if (!Array.isArray(environments)) return;
  const rule = "invalid-environment-name";
  const names = new Set<string>();
  for (const [index, environment] of environments.entries()) {
    if (!isObject(environment)) continue;
    const name = getId(environment.name);
    const namePlace = getChild(getChild(place, index), "name");
    if (name === undefined) {
      if (environments.length > 1) {
        yield [rule, "Each of two or more environments must have a name.", namePlace];
      }
    } else if (names.has(name)) {
      yield [rule, `Two environments have the name ${show(name)}.`, namePlace];
    } else {
      names.add(name);
    }
  }
}

function checkTimes(place: Place, value: JsonObject): Problem[] {
  const { start_time: start, end_time: end } = value;
  if (!isAfter(start, end)) return [];
  const message = `The start_time ${show(start)} is after the end_time ${show(end)}.`;
  return [["chronology-inversion", message, getChild(place, "end_time"), "WARNING"]];
}

/** An object with no known payload is correct in a newer minor version if it has an unknown one. */
function getEmptySeverity(
  { definition }: Place,
  value: JsonObject,
  isNewerMinor: boolean,
): Severity {
  if (!isNewerMinor) return "ERROR";
  const known = getDefinition(definition).properties ?? {};
  return Object.keys(value).some((key) => !Object.hasOwn(known, key)) ? "INFO" : "ERROR";
}

/** Returns the places from the record down to a place. */
function getWay(place: Place): Place[] {
  const way: Place[] = [];
  for (let at: Place | undefined = place; at !== undefined; at = at.parent) way.push(at);
  return way.reverse();
}

/** Returns the text of a path, for example "step.content[0].type". It cuts a long key. */
function getPath(place: Place): string {
  const keys = getWay(place).map(({ key }) => {
    if (typeof key === "number") return `[${key}]`;
    return key.length > MAX_KEY_LENGTH ? `.${key.slice(0, MAX_KEY_LENGTH)}…` : `.${key}`;
  });
  // The first key is the empty one of the record.
  return keys.join("").slice(2);
}

/** Finds the identifiers of the trajectory, the step and the action around a place. */
function findIds(place: Place): Pick<Finding, "trajectory_id" | "step_id" | "action_id"> {
  const ids: Pick<Finding, "trajectory_id" | "step_id" | "action_id"> = {};
  for (const { definition, value } of getWay(place)) {
    if (!isObject(value)) continue;
    const { trajectory_id, step_id, action_id } = value;
    // The fields of an object can have its definition too, so the first place is the object.
    if (definition.endsWith("Record") && getId(trajectory_id) !== undefined) {
      ids.trajectory_id ??= trajectory_id as string;
    } else if (/^Step(Event)?$/.test(definition) && Number.isSafeInteger(step_id)) {
      ids.step_id ??= step_id as number;
    } else if (/^Action(Event)?$/.test(definition) && getId(action_id) !== undefined) {
      ids.action_id ??= action_id as string;
    }
  }
  return ids;
}

/** The number of canonical actions of the type "multi" down to a place. */
function getDepth(place: Place): number {
  return getWay(place).filter(({ key }) => key === "multi").length;
}

function getTypeName(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value === "bigint" ? "integer" : typeof value;
}

function describeRange({ minimum, maximum }: JsonSchema): string {
  return maximum === undefined ? `${minimum} or more` : `from ${minimum} to ${maximum}`;
}

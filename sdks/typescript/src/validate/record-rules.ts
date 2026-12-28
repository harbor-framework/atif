import type { Finding, Severity } from "../findings.ts";
import { NUMBER_FIELDS } from "../generated/number-fields.ts";
import { isObject, type JsonObject } from "../json.ts";
import { checkSchema, getDefinition, joinPath, type SchemaError } from "./schema.ts";
import { isAfter } from "./timestamp.ts";

export type Report = (finding: Finding) => void;

type Problem = [rule: string, message: string, path: string, severity?: Severity];

interface TokenFields {
  input: string;
  output: string;
  cacheRead: string;
  cacheWrite: string;
  reasoning: string;
}

const INT64_MAX = 2n ** 63n - 1n;
const RANGES: { [type: string]: { min: number | bigint; max: number | bigint } } = {
  int32: { min: -(2 ** 31), max: 2 ** 31 - 1 },
  int64: { min: -INT64_MAX - 1n, max: INT64_MAX },
};
// No field name has two widths. A test checks this.
const INTEGER_TYPES = new Map(
  Object.values(NUMBER_FIELDS)
    .flatMap((fields) => Object.entries(fields))
    .map(([field, type]): [string, string] => [field, type.replace("[]", "")])
    .filter(([, type]) => type in RANGES),
);

const V2_VERSION = /^ATIF-v2\.(?:0|[1-9]\d*)$/;
const REVERSE_DNS = /^[A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)+$/;
const URI =
  /^[A-Za-z][A-Za-z0-9+.-]*:(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-._~:/?[\]@!$&'()*+,;=])+(?:#(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-._~:/?@!$&'()*+,;=])*)?$/;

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

const STEP_TOKENS: TokenFields = {
  input: "input_tokens",
  output: "output_tokens",
  cacheRead: "cache_read_tokens",
  cacheWrite: "cache_write_tokens",
  reasoning: "reasoning_tokens",
};
const FINAL_TOKENS: TokenFields = {
  input: "total_input_tokens",
  output: "total_output_tokens",
  cacheRead: "total_cache_read_tokens",
  cacheWrite: "total_cache_write_tokens",
  reasoning: "total_reasoning_tokens",
};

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
    const [rule_id, message, field_path, severity = "ERROR"] = problem;
    report({
      rule_id,
      severity,
      message,
      line,
      ...findIds(record, field_path),
      ...(field_path !== "" && { field_path }),
    });
  };
  checkSchema(record, {
    onError: (error) => add(describeError(error, isNewerMinor)),
    onInteger: (field, value, path) => add(checkInteger(field, value, path)),
    onObject: (definition, value, path) => {
      if (definition.startsWith("CanonicalAction") && getDepth(path) > MAX_CANONICAL_DEPTH) {
        const limit = `${MAX_CANONICAL_DEPTH} levels`;
        add(["invalid-json", `Canonical actions are nested deeper than ${limit}.`, path]);
        return false;
      }
      for (const problem of checkObject(definition, value, path, isNewerMinor)) add(problem);
      return true;
    },
  });
}

export function isSchemaVersion(value: unknown): value is string {
  return typeof value === "string" && V2_VERSION.test(value);
}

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

/** Turns an error of the schemas into a finding. Undefined: an object rule reports it. */
function describeError(error: SchemaError, isNewerMinor: boolean): Problem | undefined {
  const { definition, keyword, schema, value, path, key = "" } = error;
  const isVersion = definition === "DocumentMeta" && path.endsWith("schema_version");
  switch (keyword) {
    case "oneOf":
    case "dependentRequired":
    case "propertyNames":
      return undefined;
    case "additionalProperties": {
      const severity = isNewerMinor ? "INFO" : "ERROR";
      return ["unknown-field", `Unknown field for ${definition}.`, joinPath(path, key), severity];
    }
    case "required":
      return [getMissingRule(definition, key), "This field is required.", joinPath(path, key)];
    case "not":
      // The only "not" outside a oneOf.
      return [
        "invalid-envelope-id",
        "A session event must not have a trajectory_id.",
        joinPath(path, "trajectory_id"),
      ];
    case "enum": {
      const severity = isNewerMinor && definition !== "DocumentType" ? "INFO" : "ERROR";
      const expected = (schema.enum as string[]).join(", ");
      return ["unknown-enum-value", `${show(value)} is not one of: ${expected}.`, path, severity];
    }
    case "const":
      if (!isVersion) {
        return ["schema-violation", `Expected ${show(schema.const)}, got ${show(value)}.`, path];
      }
      if (isSchemaVersion(value)) return undefined;
      return ["invalid-schema-version", `Expected "ATIF-v2.<minor>", got ${show(value)}.`, path];
    case "pattern":
      return [
        "invalid-sha256-urn",
        `Expected "urn:sha256:" and 64 lowercase hexadecimal digits, got ${show(value)}.`,
        path,
      ];
    case "type":
      return ["schema-violation", `Expected ${schema.type}, got ${getTypeName(value)}.`, path];
    case "format":
      return ["schema-violation", `${show(value)} is not an RFC 3339 timestamp.`, path];
    case "anyOf":
      return ["schema-violation", `${definition} must have a digest or a uri.`, path];
    case "minimum":
    case "maximum":
      // checkInteger reports a number that is not exact.
      if (schema.type === "integer" && getInteger(value) === undefined) return undefined;
      return ["schema-violation", `${value} is not in the range: ${describe(schema)}.`, path];
    default:
      return ["schema-violation", `The value is too short: ${describe(schema)}.`, path];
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

function checkInteger(field: string, value: number | bigint, path: string): Problem | undefined {
  const type = INTEGER_TYPES.get(field) ?? "int64";
  const { min, max } = RANGES[type] as (typeof RANGES)[string];
  if (value < min || value > max) {
    return ["integer-out-of-range", `${value} is out of the range of ${type}.`, path];
  }
  if (getInteger(value) === undefined) {
    return ["schema-violation", `${value} is above 2^53 and has no exact digits.`, path];
  }
  return undefined;
}

function checkObject(
  definition: string,
  value: JsonObject,
  path: string,
  isNewerMinor: boolean,
): Iterable<Problem> {
  switch (definition) {
    case "TrajectoryEvent":
      return checkEvent(value, path, isNewerMinor);
    case "ContentPartBase":
    case "OutputContentPartBase":
      return checkContentPart(definition, value, path, isNewerMinor);
    case "CanonicalVariantUnion":
      return checkCanonicalAction(value, path, isNewerMinor);
    case "StepMetrics":
    case "GranularTokenUsage":
      return checkTokens(value, path, STEP_TOKENS);
    case "FinalMetrics":
      return checkTokens(value, path, FINAL_TOKENS);
    case "Extensions":
      return Object.keys(value).flatMap((name) => checkNamespace(name, joinPath(path, name)));
    case "ExtensionPayload":
      return checkNamespace(value.namespace, joinPath(path, "namespace"));
    case "TrajectoryProperties":
    case "ManifestTrajectory":
    case "TrajectoryPatch":
      return [
        ...checkEnvironments(value.environments, joinPath(path, "environments")),
        ...checkTimes(value, path),
      ];
    case "Session":
    case "Step":
    case "StepEvent":
    case "Action":
    case "ActionEvent":
      return checkTimes(value, path);
    default:
      return [];
  }
}

function* checkEvent(event: JsonObject, path: string, isNewerMinor: boolean): Iterable<Problem> {
  const payloads = EVENT_PAYLOADS.filter((key) => Object.hasOwn(event, key));
  const hasBranch = Object.hasOwn(event, "branch");
  if (payloads.length === 0 && !hasBranch) {
    const severity = getEmptySeverity("TrajectoryEvent", event, isNewerMinor);
    const message = `An event must have one of: ${EVENT_PAYLOADS.join(", ")}, branch.`;
    yield ["schema-violation", message, path, severity];
  }
  if (payloads.length > 1) {
    yield [
      "schema-violation",
      `An event must have one payload, got: ${payloads.join(", ")}.`,
      path,
    ];
  }
  if (hasBranch && payloads.some((key) => key !== "step")) {
    const message = "A branch must be alone or together with a step.";
    yield ["invalid-branch", message, joinPath(path, "branch")];
  }
}

function* checkContentPart(
  definition: string,
  part: JsonObject,
  path: string,
  isNewerMinor: boolean,
): Iterable<Problem> {
  const rule = "invalid-content-part";
  const known = getDefinition(definition).properties as JsonObject;
  const allowed = [...new Set(Object.values(CONTENT_PAYLOADS))].filter((key) => key in known);
  const [payload, ...others] = allowed.filter((key) => Object.hasOwn(part, key));
  if (payload === undefined) {
    const severity = getEmptySeverity(definition, part, isNewerMinor);
    yield [rule, `A content part must have one of: ${allowed.join(", ")}.`, path, severity];
    return;
  }
  if (others.length > 0) {
    const all = [payload, ...others].join(", ");
    yield [rule, `A content part must have one payload, got: ${all}.`, path];
    return;
  }
  const { type, source } = part;
  if (typeof type !== "string" || !Object.hasOwn(CONTENT_PAYLOADS, type)) return;
  const expected = CONTENT_PAYLOADS[type] as string;
  // The enum of the type reports a type that is not allowed here.
  if (!allowed.includes(expected)) return;
  if (expected !== payload) {
    const message = `A content part of the type "${type}" must have ${expected}, got ${payload}.`;
    yield [rule, message, joinPath(path, "type")];
  } else if (MEDIA_TYPES.includes(type) && isObject(source)) {
    const mediaType = getId(source.media_type);
    if (mediaType !== undefined && !mediaType.toLowerCase().startsWith(`${type}/`)) {
      const message = `Expected a media type that starts with "${type}/", got ${show(mediaType)}.`;
      yield [rule, message, joinPath(path, "source.media_type")];
    }
  }
}

function* checkCanonicalAction(
  action: JsonObject,
  path: string,
  isNewerMinor: boolean,
): Iterable<Problem> {
  const rule = "invalid-canonical-action";
  const variants = CANONICAL_TYPES.filter(
    (type) => type !== "mcp_tool" && Object.hasOwn(action, type),
  );
  if (variants.length > 1) {
    yield [rule, `A canonical action must have one variant, got: ${variants.join(", ")}.`, path];
    return;
  }
  if (variants.length === 0 && !Object.hasOwn(action, "mcp")) {
    const severity = getEmptySeverity("CanonicalAction", action, isNewerMinor);
    yield [rule, "A canonical action must have a variant or mcp.", path, severity];
    return;
  }
  const { type } = action;
  const expected = variants[0] ?? "mcp_tool";
  if (CANONICAL_TYPES.includes(type as string) && type !== expected) {
    yield [rule, `Expected the type "${expected}", got ${show(type)}.`, joinPath(path, "type")];
  }
}

/** The input tokens include the cache tokens, and the output tokens include the reasoning tokens. */
function* checkTokens(metrics: JsonObject, path: string, names: TokenFields): Iterable<Problem> {
  yield* checkTotal(metrics, path, names.input, [names.cacheRead, names.cacheWrite]);
  yield* checkTotal(metrics, path, names.output, [names.reasoning]);
}

function* checkTotal(
  metrics: JsonObject,
  path: string,
  total: string,
  parts: string[],
): Iterable<Problem> {
  // The type check reports a null.
  const present = parts.filter((name) => (metrics[name] ?? null) !== null);
  if (present.length === 0) return;
  const rule = "non-inclusive-tokens";
  if ((metrics[total] ?? null) === null) {
    yield [rule, `${total} is required with ${present.join(", ")}.`, joinPath(path, total)];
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
    const message = `${total} (${count}) must include ${present.join(" + ")} (${sum}).`;
    yield [rule, message, joinPath(path, total)];
  }
}

function checkNamespace(name: unknown, path: string): Problem[] {
  // The schema reports an empty namespace of an extension record.
  if (typeof name !== "string" || REVERSE_DNS.test(name) || URI.test(name)) return [];
  const message = `${show(name)} must be a reverse DNS name ("com.example.ext") or a URI.`;
  return [["schema-violation", message, path]];
}

function* checkEnvironments(environments: unknown, path: string): Iterable<Problem> {
  if (!Array.isArray(environments)) return;
  const rule = "invalid-environment-name";
  const names = new Set<string>();
  for (const [index, environment] of environments.entries()) {
    if (!isObject(environment)) continue;
    const name = getId(environment.name);
    const namePath = `${path}[${index}].name`;
    if (name === undefined) {
      if (environments.length > 1) {
        yield [rule, "Each of two or more environments must have a name.", namePath];
      }
    } else if (names.has(name)) {
      yield [rule, `Two environments have the name ${show(name)}.`, namePath];
    } else {
      names.add(name);
    }
  }
}

function checkTimes(value: JsonObject, path: string): Problem[] {
  const { start_time: start, end_time: end } = value;
  if (!isAfter(start, end)) return [];
  const message = `The start_time ${show(start)} is after the end_time ${show(end)}.`;
  return [["chronology-inversion", message, joinPath(path, "end_time"), "WARNING"]];
}

/** An object with no known payload is correct in a newer minor version if it has an unknown one. */
function getEmptySeverity(definition: string, value: JsonObject, isNewerMinor: boolean): Severity {
  if (!isNewerMinor) return "ERROR";
  const known = getDefinition(definition).properties as JsonObject;
  return Object.keys(value).some((key) => !Object.hasOwn(known, key)) ? "INFO" : "ERROR";
}

/** Finds the identifiers of the trajectory, the step and the action around a field. */
function findIds(
  record: JsonObject,
  path: string,
): Pick<Finding, "trajectory_id" | "step_id" | "action_id"> {
  const { meta } = record;
  const event = isObject(record.event) ? record.event : {};
  const step = path.startsWith("event.step") ? event.step : path.startsWith("step") && record.step;
  const manifestIndex = /^meta\.manifest\.trajectories\[(\d+)\]/.exec(path)?.[1];
  const actionIndex = /^(?:event\.)?step\.actions\[(\d+)\]/.exec(path)?.[1];

  let owner: unknown = record;
  if (manifestIndex !== undefined && isObject(meta) && isObject(meta.manifest)) {
    owner = (meta.manifest.trajectories as unknown[])[Number(manifestIndex)];
  }
  let action: unknown = path.startsWith("event.action") && event.action;
  if (actionIndex !== undefined && isObject(step)) {
    action = (step.actions as unknown[])[Number(actionIndex)];
  }
  const trajectoryId = isObject(owner) ? getId(owner.trajectory_id) : undefined;
  const stepId = isObject(step) ? step.step_id : undefined;
  const actionId = isObject(action) ? getId(action.action_id) : undefined;
  return {
    ...(trajectoryId !== undefined && { trajectory_id: trajectoryId }),
    ...(Number.isSafeInteger(stepId) && { step_id: stepId as number }),
    ...(actionId !== undefined && { action_id: actionId }),
  };
}

function getDepth(path: string): number {
  return path.split(".multi.actions[").length - 1;
}

function getTypeName(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value === "bigint" ? "integer" : typeof value;
}

function describe(schema: JsonObject): string {
  return Object.entries(schema)
    .filter(([key]) => key.startsWith("min") || key.startsWith("max"))
    .map(([key, value]) => `${key} ${value}`)
    .join(", ");
}

/** Shows a value of the document in a message. */
function show(value: unknown): string {
  const text = typeof value === "string" ? JSON.stringify(value) : String(value);
  return text.length > 100 ? `${text.slice(0, 100)}…` : text;
}

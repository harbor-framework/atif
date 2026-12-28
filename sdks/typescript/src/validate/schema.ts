import {
  atifRecordSchema,
  canonicalActionsSchema,
  commonDefsSchema,
  type JsonSchema,
} from "../generated/schemas.ts";
import { isObject, type JsonObject } from "../json.ts";
import { parseTimestamp } from "./timestamp.ts";

/** A keyword of the schema that a value does not match. */
export interface SchemaError {
  /** The definition of the schema that has the keyword, for example "StepEvent". */
  definition: string;
  keyword: string;
  schema: JsonSchema;
  value: unknown;
  path: string;
  /** The key that is missing (required), unknown (additionalProperties) or wrong (propertyNames). */
  key?: string;
}

/** Follows the check through a record. */
export interface SchemaVisitor {
  onError(error: SchemaError): void;
  /** Called before the check of an object against a definition. False stops the check of the object. */
  onObject(definition: string, value: JsonObject, path: string): boolean;
  /** Called for each integer. The field of an item is the field of its array. */
  onInteger(field: string, value: number | bigint, path: string): void;
}

interface Place {
  definition: string;
  field: string;
  path: string;
}

const definitions = new Map<string, JsonSchema>(
  [atifRecordSchema, canonicalActionsSchema, commonDefsSchema].flatMap(({ $defs }) =>
    Object.entries($defs as Record<string, JsonSchema>),
  ),
);
const patterns = new Map<string, RegExp>();

/**
 * Checks a record against the official JSON Schemas. It supports only the keywords that they use.
 * It needs no code generation, so it runs under a strict content security policy.
 *
 * A failed oneOf, anyOf or not gives one error, and no errors for its branches.
 */
export function checkSchema(record: unknown, visitor?: SchemaVisitor): boolean {
  return check(
    atifRecordSchema,
    record,
    { definition: "AtifRecord", field: "", path: "" },
    visitor,
  );
}

export function getDefinition(name: string): JsonSchema {
  const definition = definitions.get(name);
  if (definition === undefined) throw new Error(`The schemas have no definition ${name}`);
  return definition;
}

export function joinPath(path: string, key: string): string {
  return path === "" ? key : `${path}.${key}`;
}

function check(
  schema: JsonSchema,
  value: unknown,
  place: Place,
  visitor: SchemaVisitor | undefined,
): boolean {
  let isValid = true;
  const fail = (keyword: string, key?: string) => {
    isValid = false;
    const { definition, path } = place;
    visitor?.onError({
      definition,
      keyword,
      schema,
      value,
      path,
      ...(key !== undefined && { key }),
    });
  };
  // The visitor sees only the parts that must match, and not the branches that can fail.
  const matches = (sub: unknown) => check(sub as JsonSchema, value, place, undefined);
  const apply = (sub: unknown, subValue = value, subPlace = place) => {
    if (!check(sub as JsonSchema, subValue, subPlace, visitor)) isValid = false;
  };

  if (typeof schema.$ref === "string") {
    const definition = schema.$ref.slice(schema.$ref.lastIndexOf("/") + 1);
    if (visitor && isObject(value) && !visitor.onObject(definition, value, place.path)) {
      return false;
    }
    apply(getDefinition(definition), value, { ...place, definition });
  }
  if (schema.type !== undefined && !hasType(value, schema.type as string)) {
    // The other keywords would only repeat this error.
    fail("type");
    return false;
  }
  if (schema.enum !== undefined && !(schema.enum as unknown[]).includes(value)) fail("enum");
  if (schema.const !== undefined && schema.const !== value) fail("const");

  if (typeof value === "string") {
    checkString(schema, value, fail);
  } else if (typeof value === "number" || typeof value === "bigint") {
    if (schema.type === "integer") visitor?.onInteger(place.field, value, place.path);
    if (schema.minimum !== undefined && value < (schema.minimum as number)) fail("minimum");
    if (schema.maximum !== undefined && value > (schema.maximum as number)) fail("maximum");
  } else if (Array.isArray(value)) {
    if (value.length < ((schema.minItems as number | undefined) ?? 0)) fail("minItems");
    if (schema.items !== undefined) {
      value.forEach((item, index) => {
        apply(schema.items, item, { ...place, path: `${place.path}[${index}]` });
      });
    }
  } else if (isObject(value)) {
    checkObject(schema, value, place, fail, apply);
  }

  for (const sub of (schema.allOf as unknown[] | undefined) ?? []) apply(sub);
  if (schema.anyOf !== undefined && !(schema.anyOf as unknown[]).some(matches)) fail("anyOf");
  if (schema.oneOf !== undefined && (schema.oneOf as unknown[]).filter(matches).length !== 1) {
    fail("oneOf");
  }
  if (schema.not !== undefined && matches(schema.not)) fail("not");
  if (schema.if !== undefined) {
    const branch = matches(schema.if) ? schema.then : schema.else;
    if (branch !== undefined) apply(branch);
  }
  return isValid;
}

function checkString(schema: JsonSchema, value: string, fail: (keyword: string) => void): void {
  const { minLength, pattern, format } = schema;
  if (minLength !== undefined && !hasLength(value, minLength as number)) fail("minLength");
  if (pattern !== undefined && !toRegExp(pattern as string).test(value)) fail("pattern");
  if (format === "date-time" && parseTimestamp(value) === undefined) fail("format");
}

function checkObject(
  schema: JsonSchema,
  value: JsonObject,
  place: Place,
  fail: (keyword: string, key?: string) => void,
  apply: (sub: unknown, subValue: unknown, subPlace: Place) => void,
): void {
  for (const key of (schema.required as string[] | undefined) ?? []) {
    if (!Object.hasOwn(value, key)) fail("required", key);
  }
  const dependencies = (schema.dependentRequired ?? {}) as Record<string, string[]>;
  for (const [trigger, required] of Object.entries(dependencies)) {
    if (!Object.hasOwn(value, trigger)) continue;
    for (const key of required) if (!Object.hasOwn(value, key)) fail("dependentRequired", key);
  }
  const { additionalProperties, propertyNames, minProperties } = schema;
  const properties = schema.properties as JsonObject | undefined;
  if (minProperties === undefined && !properties && !additionalProperties && !propertyNames) return;

  const keys = Object.keys(value);
  if (keys.length < ((minProperties as number | undefined) ?? 0)) fail("minProperties");
  for (const key of keys) {
    const names = propertyNames as JsonSchema | undefined;
    if (names !== undefined && !check(names, key, place, undefined)) fail("propertyNames", key);
    let sub: unknown = additionalProperties;
    if (properties !== undefined && Object.hasOwn(properties, key)) {
      sub = properties[key];
    }
    if (sub === false) fail("additionalProperties", key);
    else if (sub !== undefined && sub !== true) {
      apply(sub, value[key], { ...place, field: key, path: joinPath(place.path, key) });
    }
  }
}

function hasType(value: unknown, type: string): boolean {
  switch (type) {
    case "object":
      return isObject(value);
    case "array":
      return Array.isArray(value);
    case "integer":
      return typeof value === "bigint" || Number.isInteger(value);
    case "number":
      return typeof value === "bigint" || typeof value === "number";
    default:
      return typeof value === type;
  }
}

/** JSON Schema counts characters. A character outside the basic plane has a string length of 2. */
function hasLength(value: string, minimum: number): boolean {
  return value.length >= 2 * minimum || [...value].length >= minimum;
}

function toRegExp(pattern: string): RegExp {
  let regExp = patterns.get(pattern);
  if (regExp === undefined) {
    regExp = new RegExp(pattern, "u");
    patterns.set(pattern, regExp);
  }
  return regExp;
}

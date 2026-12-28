import {
  atifRecordSchema,
  canonicalActionsSchema,
  commonDefsSchema,
} from "../generated/schemas.ts";
import { isObject, type JsonObject } from "../json.ts";
import { parseTimestamp } from "./timestamp.ts";

/** These keywords have no effect on the check. */
type Annotation = "$schema" | "$id" | "$comment" | "title" | "description";

/**
 * The keywords that the checker supports. The generated schemas have this type, so the typecheck
 * fails when the specification uses another keyword.
 */
export interface JsonSchema extends Partial<Record<Annotation, string>> {
  $ref?: string;
  $defs?: { [name: string]: JsonSchema };
  type?: string;
  enum?: string[];
  const?: string;
  /** The number of characters. Only for 1, the length of the string gives the same result. */
  minLength?: 1;
  pattern?: string;
  format?: "date-time";
  minimum?: number;
  maximum?: number;
  minItems?: number;
  items?: JsonSchema;
  minProperties?: number;
  required?: string[];
  dependentRequired?: { [key: string]: string[] };
  properties?: { [key: string]: JsonSchema };
  propertyNames?: JsonSchema;
  additionalProperties?: boolean | JsonSchema;
  allOf?: JsonSchema[];
  anyOf?: JsonSchema[];
  oneOf?: JsonSchema[];
  not?: JsonSchema;
  if?: JsonSchema;
  then?: JsonSchema;
  else?: JsonSchema;
  /** No effect. */
  examples?: string[];
}

/** A value of a record, with the way up to the record. Only a finding needs the text of the path. */
export interface Place {
  /** Not there for the record. */
  readonly parent?: Place;
  /** The field or the index in the parent. */
  readonly key: string | number;
  readonly value: unknown;
  /** The definition of the schema around the value, for example "StepEvent". */
  readonly definition: string;
}

/** Follows the check through a record. */
interface SchemaVisitor {
  /**
   * Called for each keyword that a value does not match. `key` is the key that is missing (required),
   * unknown (additionalProperties) or wrong (propertyNames).
   */
  onError(place: Place, keyword: string, schema: JsonSchema, key: string): void;
  /** Called before the check of an object against a definition. False stops the check of the object. */
  onObject(place: Place, value: JsonObject): boolean;
  onInteger(place: Place, value: number | bigint): void;
}

type Fail = (keyword: string, key?: string) => void;

const definitions = new Map(
  [atifRecordSchema, canonicalActionsSchema, commonDefsSchema].flatMap(({ $defs = {} }) =>
    Object.entries($defs),
  ),
);

/**
 * Checks a record against the official JSON Schemas. It needs no code generation, so it runs under a
 * strict content security policy.
 *
 * A failed oneOf, anyOf or not gives one error, and no errors for its branches.
 */
export function checkSchema(record: unknown, visitor?: SchemaVisitor): boolean {
  return check(atifRecordSchema, { key: "", value: record, definition: "AtifRecord" }, visitor);
}

export function getDefinition(name: string): JsonSchema {
  const definition = definitions.get(name);
  if (definition === undefined) throw new Error(`The schemas have no definition ${name}`);
  return definition;
}

/** Returns the place of a field or an item. The value is undefined when it is not there. */
export function getChild(parent: Place, key: string | number): Place {
  const value = (parent.value as JsonObject)[key];
  return { parent, key, value, definition: parent.definition };
}

function check(schema: JsonSchema, place: Place, visitor: SchemaVisitor | undefined): boolean {
  const { value } = place;
  let isValid = true;
  const fail: Fail = (keyword, key = "") => {
    isValid = false;
    visitor?.onError(place, keyword, schema, key);
  };
  const apply = (sub: JsonSchema, subPlace = place) => {
    if (!check(sub, subPlace, visitor)) isValid = false;
  };
  // The visitor sees only the parts that must match, and not the branches that can fail.
  const matches = (sub: JsonSchema) => check(sub, place, undefined);

  if (schema.$ref !== undefined) {
    const definition = schema.$ref.slice(schema.$ref.lastIndexOf("/") + 1);
    const inner = { ...place, definition };
    if (visitor && isObject(value) && !visitor.onObject(inner, value)) return false;
    apply(getDefinition(definition), inner);
  }
  if (schema.type !== undefined && !hasType(value, schema.type)) {
    // The other keywords would only repeat this error.
    fail("type");
    return false;
  }
  if (schema.enum !== undefined && !schema.enum.includes(value as string)) fail("enum");
  if (schema.const !== undefined && schema.const !== value) fail("const");

  if (typeof value === "string") {
    if (value.length < (schema.minLength ?? 0)) fail("minLength");
    if (schema.pattern && !new RegExp(schema.pattern, "u").test(value)) fail("pattern");
    if (schema.format && parseTimestamp(value) === undefined) fail("format");
  } else if (typeof value === "number" || typeof value === "bigint") {
    if (schema.type === "integer") visitor?.onInteger(place, value);
    if (schema.minimum !== undefined && value < schema.minimum) fail("minimum");
    if (schema.maximum !== undefined && value > schema.maximum) fail("maximum");
  } else if (Array.isArray(value)) {
    if (value.length < (schema.minItems ?? 0)) fail("minItems");
    for (const index of schema.items ? value.keys() : []) {
      apply(schema.items as JsonSchema, getChild(place, index));
    }
  } else if (isObject(value)) {
    checkObject(schema, place, value, fail, apply);
  }

  schema.allOf?.forEach((sub) => {
    apply(sub);
  });
  if (schema.anyOf && !schema.anyOf.some(matches)) fail("anyOf");
  if (schema.oneOf && schema.oneOf.filter(matches).length !== 1) fail("oneOf");
  if (schema.not && matches(schema.not)) fail("not");
  if (schema.if) {
    const branch = matches(schema.if) ? schema.then : schema.else;
    if (branch !== undefined) apply(branch);
  }
  return isValid;
}

function checkObject(
  schema: JsonSchema,
  place: Place,
  value: JsonObject,
  fail: Fail,
  apply: (sub: JsonSchema, subPlace: Place) => void,
): void {
  for (const key of schema.required ?? []) if (!Object.hasOwn(value, key)) fail("required", key);
  for (const [trigger, required] of Object.entries(schema.dependentRequired ?? {})) {
    if (!Object.hasOwn(value, trigger)) continue;
    for (const key of required) if (!Object.hasOwn(value, key)) fail("dependentRequired", key);
  }
  const { properties = {}, additionalProperties = true, propertyNames, minProperties = 0 } = schema;
  // Many branches have only "required".
  if (!schema.properties && !schema.additionalProperties && !propertyNames && !minProperties)
    return;
  const keys = Object.keys(value);
  if (keys.length < minProperties) fail("minProperties");
  for (const key of keys) {
    if (propertyNames && !check(propertyNames, { ...place, value: key }, undefined)) {
      fail("propertyNames", key);
    }
    const sub = Object.hasOwn(properties, key) ? properties[key] : additionalProperties;
    if (typeof sub === "object") apply(sub, getChild(place, key));
    else if (sub === false) fail("additionalProperties", key);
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

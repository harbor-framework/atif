import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { findDrift, generateFiles, writeFiles } from "../scripts/generate.mjs";
import { NUMBER_FIELDS } from "../src/generated/number-fields.ts";
import {
  atifRecordSchema,
  canonicalActionsSchema,
  commonDefsSchema,
} from "../src/generated/schemas.ts";
import { examples } from "./generated/examples.ts";

const files = generateFiles();

test("the generated files are in sync with the spec", () => {
  assert.deepEqual(findDrift(files), []);
});

test("the check finds edited, missing and stale files", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atif-generate-"));
  t.after(() => fs.rmSync(dir, { recursive: true }));
  writeFiles(files, dir);
  assert.deepEqual(findDrift(files, dir), []);

  fs.appendFileSync(path.join(dir, "src/generated/types.ts"), "// edit\n");
  fs.rmSync(path.join(dir, "src/generated/schemas.ts"));
  fs.writeFileSync(path.join(dir, "src/generated/old.ts"), "");
  assert.deepEqual(findDrift(files, dir), [
    "out-of-date: src/generated/types.ts",
    "missing: src/generated/schemas.ts",
    "stale: src/generated/old.ts",
  ]);

  writeFiles(files, dir);
  assert.deepEqual(findDrift(files, dir), []);
});

test("all 89 types of the spec are generated", () => {
  const types = files.get("src/generated/types.ts") ?? "";
  const [fromSpec = ""] = types.split("// ---------- Not in the TypeScript blocks");
  assert.equal(fromSpec.match(/^export (interface|type) /gm)?.length, 89);
});

test("the number fields have the widths of atif.proto", () => {
  assert.equal(NUMBER_FIELDS.TrajectoryEvent?.seq, "int64");
  assert.equal(NUMBER_FIELDS.Step?.step_id, "int32");
  assert.equal(NUMBER_FIELDS.StepMetrics?.prompt_token_ids, "int64[]");
  assert.equal(NUMBER_FIELDS.Step?.modified_fields, "FieldModification{}");
  assert.equal(NUMBER_FIELDS.Action?.arguments, undefined);
});

test("the generated schemas are equal to the official files", () => {
  const read = (name: string) =>
    JSON.parse(
      fs.readFileSync(
        path.resolve(import.meta.dirname, `../../../spec/v2.0/schema/${name}.schema.json`),
        "utf8",
      ),
    );
  assert.deepEqual(atifRecordSchema, read("atif-record"));
  assert.deepEqual(canonicalActionsSchema, read("canonical-actions"));
  assert.deepEqual(commonDefsSchema, read("common-defs"));
});

test("each example line is there, and the typecheck proves that it is an AtifRecord", () => {
  assert.deepEqual(
    Object.values(examples).map((records) => records[0]?.type),
    ["meta", "meta"],
  );
});

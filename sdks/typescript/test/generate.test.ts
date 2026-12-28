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
import {
  type DocumentMeta,
  dumpRecord,
  type FieldModification,
  type StepEvent,
  type TrajectoryEvent,
} from "../src/index.ts";
import { validate } from "../src/validate/index.ts";

const EVENTS_META =
  '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}';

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
  const [fromSpec = ""] = types.split("// ---------- Partial objects");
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

test("the manifest can have a partial agent, for the types and for the validator", async () => {
  const meta: DocumentMeta = {
    schema_version: "ATIF-v2.0",
    document_type: "trajectories",
    manifest: {
      trajectories: [{ type: "trajectory", trajectory_id: "t", trajectory: { agent: {} } }],
    },
  };
  assert.deepEqual(await validate(dumpRecord({ type: "meta", meta })), []);
});

test("only an open vocabulary accepts each text, for the types and for the validator", async () => {
  const open: FieldModification = { redactions: [{ strategy: "other", reason: "other" }] };
  // @ts-expect-error The strategies of a truncation are a closed vocabulary.
  const closed: FieldModification = { truncation: { strategy: "other" } };
  const step: StepEvent = { source: "agent", modified_fields: { open, closed } };
  const event = { event_id: "1", timestamp: "2026-10-30T10:00:00Z", step };
  const line = dumpRecord({ type: "event", trajectory_id: "t", event });
  assert.deepEqual(
    (await validate(`${EVENTS_META}\n${line}`)).map(({ field_path }) => field_path),
    ["event.step.modified_fields.closed.truncation.strategy"],
  );
});

test("the objects in an event can be partial, for the types and for the validator", async () => {
  const canonical = { shell_command: { exit_code: 0 } };
  const payloads: Partial<TrajectoryEvent>[] = [
    { trajectory: { agent: { version: "2" } } },
    { action: { action_id: "a", canonical } },
    { step: { source: "agent", actions: [{ action_id: "b", canonical }] } },
  ];
  const lines = payloads.map((payload, index) => {
    const event = { event_id: `${index}`, timestamp: "2026-10-30T10:00:00Z", ...payload };
    return dumpRecord({ type: "event", trajectory_id: "t", event });
  });
  assert.deepEqual(await validate([EVENTS_META, ...lines].join("\n")), []);
});

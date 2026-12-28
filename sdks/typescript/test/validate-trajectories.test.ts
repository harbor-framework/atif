import assert from "node:assert/strict";
import { test } from "node:test";
import { validate } from "../src/validate/index.ts";
import { loadCases, measureHeap, rulesOf } from "./helpers.ts";

type Fields = { [key: string]: unknown };

const META = {
  type: "meta",
  meta: { schema_version: "ATIF-v2.0", document_type: "trajectories" },
};

function trajectory(id: string, fields: Fields = {}, envelope: Fields = {}) {
  return {
    type: "trajectory",
    ...envelope,
    trajectory_id: id,
    trajectory: { agent: { name: "a" }, ...fields },
  };
}

function step(id: string, stepId: number, fields: Fields = {}, envelope: Fields = {}) {
  return {
    type: "step",
    ...envelope,
    trajectory_id: id,
    step: { step_id: stepId, source: "agent", ...fields },
  };
}

async function check(...records: unknown[]): Promise<string[]> {
  const document = [META, ...records].map((record) => JSON.stringify(record)).join("\n");
  const findings = await validate(document);
  return findings.map(({ rule_id, line }) => `${line} ${rule_id}`);
}

const delta = (parent: string, fields: Fields = {}) => ({
  parent_trajectory_id: parent,
  parent_steps_excluded: true,
  ...fields,
});

for (const item of loadCases("v2/trajectories/invalid")) {
  test(`${item.id} gives the expected rules`, async () => {
    const findings = await validate(item.input);
    const errors = rulesOf(findings.filter(({ severity }) => severity === "ERROR"));
    assert.notEqual(item.rules.length, 0);
    assert.deepEqual(
      item.rules.filter((rule) => !errors.includes(rule)),
      [],
    );
  });
}

for (const item of loadCases("v2/trajectories/valid")) {
  test(`${item.id} gives only the expected warnings`, async () => {
    const findings = await validate(item.input);
    assert.deepEqual(rulesOf(findings), item.rules);
    assert.ok(findings.every(({ severity }) => severity === "WARNING"));
  });
}

test("a step must be in the session of its trajectory", async () => {
  const records = (sessionId?: string) => [
    trajectory("t", {}, sessionId === undefined ? {} : { session_id: sessionId }),
    step("t", 1, {}, { session_id: "s" }),
    step("t", 2),
  ];
  assert.deepEqual(await check(...records("s")), []);
  assert.deepEqual(await check(...records("other")), ["3 invalid-envelope-id"]);
  assert.deepEqual(await check(...records()), ["3 invalid-envelope-id"]);
});

test("step numbers start at first_step_id or 1, and have no gap", async () => {
  assert.deepEqual(await check(trajectory("t"), step("t", 2), step("t", 3)), [
    "3 non-contiguous-step-id",
  ]);
  assert.deepEqual(await check(trajectory("t", { first_step_id: 2 }), step("t", 2)), []);
  assert.deepEqual(await check(trajectory("t"), step("t", 1), step("t", 1)), [
    "4 non-contiguous-step-id",
  ]);
  assert.deepEqual(await check(trajectory("t", { step_count: 0, first_step_id: 1 })), [
    "2 step-count-mismatch",
  ]);
});

test("a delta trajectory needs the steps before its first step", async () => {
  const parent = [trajectory("p"), step("p", 1), step("p", 2)];
  assert.deepEqual(await check(...parent, trajectory("c", delta("p")), step("c", 3)), []);
  assert.deepEqual(await check(...parent, trajectory("c", delta("p")), step("c", 2)), []);
  assert.deepEqual(await check(...parent, trajectory("c", delta("p")), step("c", 4)), [
    "6 non-contiguous-step-id",
  ]);
  assert.deepEqual(await check(...parent, trajectory("c", delta("p", { parent_step_id: 3 }))), [
    "5 non-contiguous-step-id",
  ]);
  // The steps of the parent after a gap do not count.
  const withGap = [trajectory("p"), step("p", 1), step("p", 3), step("p", 4)];
  assert.deepEqual(await check(...withGap, trajectory("c", delta("p")), step("c", 5)), [
    "4 non-contiguous-step-id",
    "7 non-contiguous-step-id",
  ]);
  // The middle trajectory replaces step 2 and adds step 3.
  const middle = [trajectory("m", delta("p")), step("m", 2), step("m", 3)];
  assert.deepEqual(
    await check(...parent, ...middle, trajectory("c", delta("m")), step("c", 4)),
    [],
  );
  assert.deepEqual(await check(...parent, ...middle, trajectory("c", delta("m")), step("c", 5)), [
    "9 non-contiguous-step-id",
  ]);
});

test("a long chain of delta trajectories does not fill the stack", async () => {
  const records: unknown[] = [trajectory("0"), step("0", 1)];
  for (let index = 1; index < 20_000; index++) {
    records.push(trajectory(`${index}`, delta(`${index - 1}`)), step(`${index}`, index + 1));
  }
  assert.deepEqual(await check(...records), []);
});

test("each cycle gives one finding, and a trajectory that leads to it gives none", async () => {
  const child = (id: string, parent: string) => trajectory(id, { parent_trajectory_id: parent });
  assert.deepEqual(
    await check(child("x", "a"), child("b", "a"), child("a", "b"), child("self", "self")),
    ["3 lineage-cycle", "5 lineage-cycle"],
  );
});

test("a step time that goes back is a warning", async () => {
  const at = (second: number) => ({ start_time: `2026-10-30T10:00:0${second}Z` });
  const findings = await check(
    trajectory("t"),
    step("t", 1, at(2)),
    step("t", 2, at(1)),
    step("t", 3, at(2)),
  );
  assert.deepEqual(findings, ["4 chronology-inversion"]);
});

test("an action belongs to one step", async () => {
  const action = { action_id: "a", name: "n" };
  const reference = { type: "action", action_id: "a" };
  assert.deepEqual(
    await check(
      trajectory("t"),
      step("t", 1, { actions: [action], content: [reference] }),
      step("t", 2, { actions: [action] }),
      step("t", 3, { content: [reference] }),
    ),
    ["4 duplicate-action-id", "5 unresolved-action-ref"],
  );
});

test("memory use does not grow with the content of 100,000 steps", async () => {
  const encoder = new TextEncoder();
  // 100,000 steps of 4 kB are 400 MB. The rules keep only the counters.
  const text = "x".repeat(4000);
  let peak = 0;
  async function* generate() {
    yield encoder.encode(`${JSON.stringify(META)}\n`);
    yield encoder.encode(`${JSON.stringify(trajectory("t", { step_count: 100_000 }))}\n`);
    for (let index = 1; index <= 100_000; index++) {
      const record = step("t", index, { content: [{ type: "text", text }] });
      yield encoder.encode(`${JSON.stringify(record)}\n`);
      if (index % 10_000 === 0) peak = Math.max(peak, measureHeap());
    }
  }
  const before = measureHeap();
  assert.deepEqual(await validate(generate()), []);
  assert.ok(peak - before < 40e6, `the heap grew by ${peak - before} bytes`);
});

test("a finding does not keep a long value in memory", async () => {
  const parent = trajectory("t", {}, { session_id: "s".repeat(1_000_000) });
  const steps = Array.from({ length: 300 }, (_, index) =>
    step("t", index + 1, {}, { session_id: "other" }),
  );
  const document = [META, parent, ...steps].map((record) => JSON.stringify(record)).join("\n");
  const before = measureHeap();
  const findings = await validate(document);
  const size = measureHeap() - before;
  assert.equal(findings.length, 300);
  assert.ok(size < 10e6, `the findings use ${size} bytes`);
});

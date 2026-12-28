import assert from "node:assert/strict";
import { test } from "node:test";
import { validate } from "../src/validate/index.ts";
import { StepState } from "../src/validate/step-state.ts";
import { loadCases, rulesOf } from "./helpers.ts";

type Fields = { [key: string]: unknown };

const META = '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}';

/** An agent step that declares actions and refers to actions. */
const agent = (actions: string[], references: string[] = [], fields: Fields = {}) => ({
  step: {
    source: "agent",
    actions: actions.map((action_id) => ({ action_id, name: "n" })),
    content: references.map((action_id) => ({ action_id })),
    ...fields,
  },
});
const user = { step: { source: "user", content: [{ text: "Hi" }] } };
const result = (action_id: string) => ({ action: { action_id } });
const branch = (after_event_id?: string) => ({
  branch: after_event_id === undefined ? {} : { after_event_id },
});

/** Applies events with the event_id 1, 2, 3… and returns what is wrong. */
function run(...events: Fields[]): string[] {
  const state = new StepState();
  const problems = events.flatMap((event, index) =>
    state
      .apply({ event_id: `${index + 1}`, ...event }, index + 1)
      .map(({ actionId }) => `${index + 1} duplicate ${actionId}`),
  );
  const unresolved = state.findUnresolved();
  return [...problems, ...unresolved.map(({ line, actionId }) => `${line} unresolved ${actionId}`)];
}

async function check(...events: Fields[]): Promise<string[]> {
  const lines = events.map(({ trajectory_id = "t", ...event }, index) => {
    const timestamp = "2026-10-30T10:00:01Z";
    const content = { event_id: `${index + 1}`, timestamp, ...event };
    return JSON.stringify({ type: "event", trajectory_id, event: content });
  });
  const findings = await validate([META, ...lines].join("\n"));
  return findings.map(({ rule_id, line }) => `${(line as number) - 1} ${rule_id}`);
}

for (const item of loadCases("v2/events/invalid")) {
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

for (const item of loadCases("v2/events/valid")) {
  test(`${item.id} gives only the expected findings, and no error`, async () => {
    const findings = await validate(item.input);
    assert.deepEqual(rulesOf(findings), item.rules.toSorted());
    assert.ok(findings.every(({ severity }) => severity !== "ERROR"));
  });
}

test("state: an open step takes the next events of the agent", () => {
  assert.deepEqual(run(agent(["a"]), agent([], ["a"])), []);
  // The action comes after the reference.
  assert.deepEqual(run(agent([], ["a"]), agent(["a"])), []);
});

test("state: a user step, a stop reason, a result or another response closes a step", () => {
  const unresolved = ["3 unresolved a"];
  assert.deepEqual(run(agent(["a"]), user, agent([], ["a"])), unresolved);
  assert.deepEqual(run(agent(["a"]), result("a"), agent([], ["a"])), unresolved);
  const stop = { stop_reason: "tools" };
  assert.deepEqual(run(user, agent(["a"], [], stop), agent([], ["a"])), unresolved);
  assert.deepEqual(
    run(
      user,
      { response_id: "r1", ...agent(["a"]) },
      { response_id: "r2", ...agent(["a"], ["a"]) },
    ),
    ["3 duplicate a", "3 unresolved a"],
  );
});

test("state: a response_id finds its step again", () => {
  assert.deepEqual(
    run({ response_id: "r", ...agent(["a"]) }, result("a"), user, {
      response_id: "r",
      ...agent([], ["a"]),
    }),
    [],
  );
});

test("state: a response_id also finds the step of a user", () => {
  const response = { response_id: "r" };
  const message = agent([], ["a"], { source: "user" });
  assert.deepEqual(run({ ...response, ...message }, { ...response, ...agent(["a"]) }), []);
  // The turn of the agent stays closed.
  assert.deepEqual(
    run({ ...response, ...user }, { ...response, ...agent(["a"]) }, agent([], ["a"])),
    ["3 unresolved a"],
  );
  // The first step of the response stays its step.
  const start = { ...response, ...agent(["a"]) };
  assert.deepEqual(run(start, { ...response, ...user }, { ...response, ...agent([], ["a"]) }), []);
});

test("state: late metrics belong to the last agent step", () => {
  const late = { response_id: "r", step: { source: "agent", metrics: {} } };
  assert.deepEqual(run(agent(["a"]), user, late, { response_id: "r", ...agent([], ["a"]) }), []);
  assert.deepEqual(run(late, { response_id: "r", ...agent(["a"], ["a"]) }), []);
});

test("state: a rewind restores the open step and forgets the later actions", () => {
  // Event 3 replaces event 2, and it goes on with the step of event 1.
  assert.deepEqual(
    run(agent(["a"]), agent(["b"]), { ...branch("1"), ...agent(["b"], ["a", "b"]) }),
    [],
  );
  assert.deepEqual(run(agent(["a"]), agent(["b"]), { ...branch("1"), ...agent([], ["b"]) }), [
    "3 unresolved b",
  ]);
});

test("state: a rewind keeps the errors of the old branch", () => {
  assert.deepEqual(run(user, agent([], ["a"]), { ...branch("1"), ...agent(["a"]) }), [
    "2 unresolved a",
  ]);
});

test("state: a later event can go on with an old branch and declare the action", () => {
  const start = { response_id: "r", ...agent([], ["a"]) };
  const rejoin = { ...branch("1"), response_id: "r", ...agent(["a"]) };
  assert.deepEqual(run(start, { ...branch(), ...user }, rejoin), []);
  assert.deepEqual(run(start, { ...branch(), ...user }, branch("1"), rejoin), []);
  assert.deepEqual(run(start, branch("1"), rejoin), []);
  // The third branch is the trunk, so event 1 is the end of a branch in the result.
  assert.deepEqual(run(start, { ...branch(), ...user }, rejoin, { ...branch(), ...user }), [
    "1 unresolved a",
  ]);
});

test("state: a retry after the user step can declare the same action", () => {
  assert.deepEqual(
    run(user, agent(["a"]), result("a"), { ...branch("1"), ...agent(["a"], ["a"]) }, result("a")),
    [],
  );
});

test("state: a branch from the root starts with no open step", () => {
  assert.deepEqual(run(agent(["a"]), { ...branch(), ...agent(["a"], ["a"]) }), []);
  assert.deepEqual(run(agent(["a"]), branch(), agent([], ["a"])), ["3 unresolved a"]);
});

test("state: a standalone branch event is a place to go back to", () => {
  assert.deepEqual(
    run(agent(["a"]), user, branch("1"), user, { ...branch("3"), ...agent([], ["a"]) }),
    [],
  );
});

test("state: a late result for an old branch does not touch the active branch", () => {
  const events = [
    user,
    { response_id: "r1", ...agent(["a"]) },
    { ...branch("1"), ...agent(["b"]) },
    result("a"),
  ];
  // The step of "b" is still open after the late result.
  assert.deepEqual(run(...events, agent([], ["b"])), []);
  // After the late result, the step of "a" is on the old branch, and it is closed.
  assert.deepEqual(run(...events, { ...branch("4"), response_id: "r1", ...agent([], ["a"]) }), []);
  assert.deepEqual(run(...events, { ...branch("4"), ...agent([], ["a"]) }), ["5 unresolved a"]);
});

test("state: an unknown branch target does not change the state", () => {
  assert.deepEqual(run(agent(["a"]), { ...branch("zzz"), ...agent([], ["a"]) }), []);
});

test("a branch must go back to an earlier event of the same trajectory", async () => {
  assert.deepEqual(await check(user, branch("1")), []);
  assert.deepEqual(await check(user, branch("2")), ["2 invalid-branch"]);
  assert.deepEqual(await check({ trajectory_id: "other", ...user }, branch("1")), [
    "2 invalid-branch",
  ]);
  assert.deepEqual(await check({ trajectory: {} }, branch("1")), ["2 invalid-branch"]);
});

test("a second delivery of an event is a warning only", async () => {
  const event = { event_id: "x", ...agent(["a"], ["a"], { stop_reason: "tools" }) };
  assert.deepEqual(await check(event, event), ["2 duplicate-event-id"]);
});

test("each trajectory has its own events, and seq is for the whole stream", async () => {
  const event = { event_id: "x", ...user };
  assert.deepEqual(
    await check(
      { ...event, trajectory_id: "a", seq: 2 },
      { ...event, trajectory_id: "b", seq: 1 },
      { ...user, seq: 2 },
    ),
    ["2 schema-violation"],
  );
});

test("patches can make a cycle of parents", async () => {
  const patch = (trajectory_id: string, parent_trajectory_id: string) => ({
    trajectory_id,
    trajectory: { parent_trajectory_id },
  });
  assert.deepEqual(await check(patch("a", "b"), patch("b", "a")), ["1 lineage-cycle"]);
});

test("many branches on a long history do not take a quadratic time", () => {
  const start = performance.now();
  const size = 20_000;
  const state = new StepState();
  let line = 0;
  const apply = (event_id: string, event: Fields) => {
    line++;
    assert.deepEqual(state.apply({ event_id, ...event }, line), []);
  };
  for (let index = 0; index < size; index++) {
    apply(`main ${index}`, agent([`action ${index}`], [`missing ${index}`], { stop_reason: "x" }));
  }
  // Each branch declares the action again, and goes back to one of two long histories.
  apply("other 0", { ...agent(["action 0"]), ...branch() });
  for (let index = 1; index < size; index++) apply(`other ${index}`, agent([`action ${index}`]));
  for (let index = 0; index < size; index++) {
    const target = `${index % 2 === 0 ? "main" : "other"} ${size - 1}`;
    apply(`branch ${index}`, { ...agent(["late"], ["late"]), ...branch(target) });
  }
  // A late result for an action of the first branch.
  apply("root", { ...user, ...branch() });
  for (let index = 0; index < size; index++) apply(`result ${index}`, result(`action ${index}`));
  assert.equal(state.findUnresolved().length, size);
  assert.ok(performance.now() - start < 20_000);
});

test("one event with very many actions or references does not overflow the stack", async () => {
  const ids = Array.from({ length: 200_000 }, (_, index) => `a${index}`);
  const state = new StepState();
  assert.equal(state.apply({ event_id: "1", ...agent(ids) }, 1).length, 0);
  assert.equal(state.apply({ event_id: "2", ...user }, 2).length, 0);
  assert.equal(state.apply({ event_id: "3", ...agent(ids, ids) }, 3).length, ids.length);
  assert.equal(state.findUnresolved().length, ids.length);
});

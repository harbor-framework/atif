import assert from "node:assert/strict";
import { test } from "node:test";
import { gzipSync } from "node:zlib";
import { Ajv2020 } from "ajv/dist/2020.js";
import addFormats from "ajv-formats";
import { NUMBER_FIELDS } from "../src/generated/number-fields.ts";
import {
  atifRecordSchema,
  canonicalActionsSchema,
  commonDefsSchema,
} from "../src/generated/schemas.ts";
import { type Finding, LimitExceededError, validate } from "../src/validate/index.ts";
import { checkRecord } from "../src/validate/record-rules.ts";
import { checkSchema } from "../src/validate/schema.ts";
import { isAfter, parseTimestamp } from "../src/validate/timestamp.ts";
import { type ConformanceCase, createRandom, loadCases, rulesOf } from "./helpers.ts";

type Json = { [key: string]: unknown };

const SCHEMAS = [commonDefsSchema, canonicalActionsSchema, atifRecordSchema];
const ajv = new Ajv2020({ strict: false });
addFormats.default(ajv);
for (const schema of SCHEMAS) ajv.addSchema(schema);
const isValidForAjv = ajv.getSchema(atifRecordSchema.$id as string) as (value: unknown) => boolean;

const validCases = [...loadCases("v2/events/valid"), ...loadCases("v2/trajectories/valid")];
const invalidCases = [...loadCases("v2/events/invalid"), ...loadCases("v2/trajectories/invalid")];

const META = '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}';

function parseLines({ input }: ConformanceCase): Json[] {
  return input
    .toString()
    .split("\n")
    .flatMap((line) => {
      try {
        const value = JSON.parse(line);
        return typeof value === "object" && !Array.isArray(value) ? [value] : [];
      } catch {
        return [];
      }
    });
}

function errorsOf(findings: Finding[]): Finding[] {
  return findings.filter((finding) => finding.severity === "ERROR");
}

function checkOne(record: Json, isNewerMinor = false): Finding[] {
  const findings: Finding[] = [];
  checkRecord(record, 1, isNewerMinor, (finding) => findings.push(finding));
  return findings;
}

function stepEvent(step: string, event = ""): string {
  const start = '{"type":"event","trajectory_id":"t","event":{"event_id":"e","timestamp":';
  return `${META}\n${start}"2026-10-30T10:00:01Z"${event},"step":{"source":"agent",${step}}}}`;
}

async function summarize(document: string): Promise<string[]> {
  const findings = await validate(document);
  return findings.map(({ rule_id, field_path }) => `${rule_id} ${field_path}`);
}

const TRAJECTORIES_META = META.replace('"events"', '"trajectories"');
const agent = { agent: { name: "a" } };
const timestamp = "2026-10-30T10:00:01Z";

/** Checks that have no conformance case. A document is a meta record and more records. */
const SHORT_DOCUMENTS: [name: string, meta: string, records: unknown[], findings: string[]][] = [
  [
    "two sessions with one session_id",
    TRAJECTORIES_META,
    [
      { type: "session", session_id: "s", session: {} },
      { type: "session", session_id: "s", session: {} },
    ],
    ["3 duplicate-record-id session_id"],
  ],
  [
    "a trajectory with no parent that has a depth or ancestors",
    TRAJECTORIES_META,
    [
      { type: "trajectory", trajectory_id: "a", trajectory: { ...agent, trajectory_depth: 0 } },
      { type: "trajectory", trajectory_id: "b", trajectory: { ...agent, trajectory_depth: 1 } },
      {
        type: "trajectory",
        trajectory_id: "c",
        trajectory: { ...agent, ancestor_trajectory_ids: ["a"] },
      },
    ],
    [
      "3 schema-violation trajectory.trajectory_depth",
      "4 schema-violation trajectory.ancestor_trajectory_ids",
    ],
  ],
  [
    "environments with one name, or with no name",
    TRAJECTORIES_META,
    [
      {
        type: "trajectory",
        trajectory_id: "a",
        trajectory: { ...agent, environments: [{ name: "x" }, { name: "x" }, {}] },
      },
      { type: "trajectory", trajectory_id: "b", trajectory: { ...agent, environments: [{}] } },
    ],
    [
      "2 invalid-environment-name trajectory.environments[1].name",
      "2 invalid-environment-name trajectory.environments[2].name",
    ],
  ],
  [
    "no schema_version",
    '{"type":"meta","meta":{"document_type":"events"}}',
    [],
    ["1 invalid-schema-version meta.schema_version"],
  ],
  [
    "no identifier in the envelope of a trajectories document",
    TRAJECTORIES_META,
    [
      { type: "session", session: {} },
      { type: "trajectory", trajectory: agent },
      { type: "step", step: { step_id: 1, source: "user" } },
    ],
    [
      "2 invalid-envelope-id session_id",
      "3 invalid-envelope-id trajectory_id",
      "4 invalid-envelope-id trajectory_id",
    ],
  ],
  [
    "no identifier in the envelope of an event",
    META,
    [
      { type: "event", event: { event_id: "1", timestamp, step: { source: "user" } } },
      { type: "event", event: { event_id: "1", timestamp, session: {} } },
    ],
    ["2 invalid-envelope-id trajectory_id", "3 invalid-envelope-id session_id"],
  ],
  [
    "two session events with one event_id",
    META,
    [
      { type: "event", session_id: "s", event: { event_id: "1", timestamp, session: {} } },
      { type: "event", session_id: "s", event: { event_id: "1", timestamp, session: {} } },
      { type: "event", session_id: "other", event: { event_id: "1", timestamp, session: {} } },
    ],
    ["3 duplicate-event-id event.event_id"],
  ],
  [
    "records without a type",
    META,
    [{}, { type: null }, { type: "" }, []],
    [
      "2 schema-violation type",
      "3 schema-violation type",
      "4 invalid-record-type type",
      "5 invalid-document-framing undefined",
    ],
  ],
];

for (const [name, meta, records, expected] of SHORT_DOCUMENTS) {
  test(`short document: ${name}`, async () => {
    const lines = [meta, ...records.map((record) => JSON.stringify(record))];
    const findings = await validate(lines.join("\n"));
    assert.deepEqual(
      findings.map(({ line, rule_id, field_path }) => `${line} ${rule_id} ${field_path}`),
      expected,
    );
  });
}

test("a newer minor version gives INFO findings for unknown names", async () => {
  const item = validCases.find(({ id }) => id.endsWith("forward-compat-v2.1")) as ConformanceCase;
  const findings = await validate(item.input);
  assert.deepEqual(rulesOf(findings), item.rules.toSorted());
  assert.ok(findings.every(({ severity }) => severity === "INFO"));
});

test("a newer minor version keeps the errors about known names", () => {
  const event = (content: unknown) =>
    checkOne(
      {
        type: "event",
        trajectory_id: "t",
        event: {
          event_id: "e",
          timestamp: "2026-10-30T10:00:01Z",
          step: { source: "agent", content: [content] },
        },
      },
      true,
    ).map(({ rule_id, severity }) => `${rule_id} ${severity}`);
  assert.deepEqual(event({}), ["invalid-content-part ERROR"]);
  assert.deepEqual(event({ type: 5, text: "a" }), ["schema-violation ERROR"]);
  assert.deepEqual(event({ text: "a", data: {}, future: 1 }), [
    "invalid-content-part ERROR",
    "unknown-field INFO",
  ]);
});

test("a finding names the place, and a wrong part gives one finding", async () => {
  const findings = await validate(
    stepEvent('"step_id":3,"actions":[{"action_id":"a","canonical":{"type":"search"}}]'),
  );
  assert.deepEqual(
    findings.map(({ message, ...rest }) => rest),
    [
      {
        rule_id: "invalid-canonical-action",
        severity: "ERROR",
        line: 2,
        trajectory_id: "t",
        step_id: 3,
        action_id: "a",
        field_path: "event.step.actions[0].canonical",
      },
    ],
  );
  assert.deepEqual(await summarize(stepEvent('"content":[{"text":"a","data":{}}]')), [
    "invalid-content-part event.step.content[0]",
  ]);
  assert.deepEqual(await summarize(stepEvent('"content":[]', ',"action":{"action_id":"a"}')), [
    "schema-violation event",
  ]);
});

test("the identifiers of a finding come only from the objects that have them", () => {
  const { meta } = JSON.parse(META);
  const foreign = { trajectory_id: "x", step_id: 9, action_id: "x" };
  const actions = [{ action_id: "a", foreign }];
  const event = {
    event_id: "e",
    timestamp,
    foreign,
    step: { source: "agent", step_id: 3, foreign, actions },
  };
  const records = [
    { type: "meta", meta, foreign },
    { type: "event", trajectory_id: "t", foreign, event },
  ];
  assert.deepEqual(
    records
      .flatMap((record) => checkOne(record))
      .map(({ rule_id, severity, message, line, ...ids }) => ids),
    [
      { field_path: "foreign" },
      { trajectory_id: "t", field_path: "foreign" },
      { trajectory_id: "t", field_path: "event.foreign" },
      { trajectory_id: "t", step_id: 3, field_path: "event.step.foreign" },
      {
        trajectory_id: "t",
        step_id: 3,
        action_id: "a",
        field_path: "event.step.actions[0].foreign",
      },
    ],
  );
});

test("a key of the document cannot confuse the path of a finding", async () => {
  assert.deepEqual(await summarize(stepEvent('"actions[0]":5')), [
    "unknown-field event.step.actions[0]",
  ]);
  const manifest = '"manifest":{"trajectories[0]":5}';
  assert.deepEqual(await summarize(META.replace('"events"', `"trajectories",${manifest}`)), [
    "unknown-field meta.manifest.trajectories[0]",
  ]);
});

test("a long key is cut in the path of each finding", async () => {
  const redactions = Array(1000).fill('{"count":0}').join();
  const fields = `{"${"k".repeat(1_000_000)}":{"redactions":[${redactions}]}}`;
  const findings = await validate(stepEvent(`"modified_fields":${fields}`));
  assert.equal(findings.length, 1000);
  assert.equal(
    findings[0]?.field_path,
    `event.step.modified_fields.${"k".repeat(100)}….redactions[0].count`,
  );
});

test("a schema_version of a wrong type gives a finding", async () => {
  for (const version of ['{"toString":0}', "[]", "null", "9007199254740993", '"ATIF-v3.0"']) {
    assert.deepEqual(await summarize(META.replace('"ATIF-v2.0"', version)), [
      "invalid-schema-version meta.schema_version",
    ]);
  }
});

test("a long value does not block the thread or fill the stack", async () => {
  const start = performance.now();
  const time = `"start_time":"2026-10-30T10:00:01.${"0".repeat(500_000)}1Z"`;
  assert.deepEqual(await validate(stepEvent(time)), []);
  const extension = (namespace: string) =>
    `${META}\n{"type":"extension","extension":{"namespace":"${namespace}","data":{}}}`;
  for (const namespace of [
    `a:${"b".repeat(15e6)}`,
    `a:${"%41".repeat(5e6)}`,
    `a${".b".repeat(7e6)}`,
  ]) {
    assert.deepEqual(await validate(extension(namespace)), []);
    assert.equal((await validate(extension(`${namespace} `))).length, 1);
  }
  assert.ok(performance.now() - start < 5000);
});

test("an extension namespace is a reverse DNS name or a URI", async () => {
  const isValid = async (namespace: string) => {
    const extension = { type: "extension", extension: { namespace, data: {} } };
    return (await validate(`${META}\n${JSON.stringify(extension)}`)).length === 0;
  };
  for (const name of [
    "a.b",
    "com.example.my_ext-1",
    "urn:x",
    "https://[::1]/a?b#c",
    "a:%4F#",
    "a:#b",
  ]) {
    assert.equal(await isValid(name), name !== "a:#b", name);
  }
  for (const name of [
    "a",
    "a.",
    ".a",
    "1.a",
    "a:",
    "1:a",
    "a:%4",
    "a:b c",
    "a:b#c#d",
    "a:b#[",
    "a:é",
  ]) {
    assert.equal(await isValid(name), false, name);
  }
});

test("integers are compared by their original digits", async () => {
  const metrics = (json: string) => summarize(stepEvent(`"metrics":{${json}}`));
  assert.deepEqual(await metrics('"input_tokens":9223372036854775807'), []);
  assert.deepEqual(await metrics('"input_tokens":9223372036854775808'), [
    "integer-out-of-range event.step.metrics.input_tokens",
  ]);
  assert.deepEqual(await metrics('"prompt_token_ids":[1,-9223372036854775809]'), [
    "integer-out-of-range event.step.metrics.prompt_token_ids[1]",
  ]);
  assert.deepEqual(await metrics('"retry_count":2147483648'), [
    "integer-out-of-range event.step.metrics.retry_count",
  ]);
  // A number with an exponent has no exact digits above 2^53, also in an int32 field.
  assert.deepEqual(await metrics('"input_tokens":1e17,"retry_count":1e17'), [
    "schema-violation event.step.metrics.input_tokens",
    "schema-violation event.step.metrics.retry_count",
  ]);
  assert.deepEqual(await metrics('"input_tokens":1e19'), [
    "integer-out-of-range event.step.metrics.input_tokens",
  ]);
  assert.deepEqual(
    await metrics('"input_tokens":9007199254740992,"cache_read_tokens":9007199254740993'),
    ["non-inclusive-tokens event.step.metrics.input_tokens"],
  );
});

test("each integer field name has one width", () => {
  const widths = new Map<string, string>();
  for (const [field, type] of Object.values(NUMBER_FIELDS).flatMap(Object.entries)) {
    if (!type.startsWith("int")) continue;
    assert.equal(widths.get(field) ?? type, type, field);
    widths.set(field, type);
  }
});

test("a null token count is a type error only", async () => {
  assert.deepEqual(await summarize(stepEvent('"metrics":{"cache_read_tokens":null}')), [
    "schema-violation event.step.metrics.cache_read_tokens",
  ]);
});

test("deep canonical actions give an error and no crash", async () => {
  const canonical = (depth: number) =>
    `${'{"type":"multi","multi":{"actions":['.repeat(depth)}{"type":"search","search":{"query":"a"}}${"]}}".repeat(depth)}`;
  const document = (depth: number) =>
    stepEvent(`"actions":[{"action_id":"a","canonical":${canonical(depth)}}]`);
  assert.deepEqual(rulesOf(await validate(document(64))), []);
  assert.deepEqual(rulesOf(await validate(document(65))), ["invalid-json"]);
  assert.deepEqual(rulesOf(await validate(document(5000))), ["invalid-json"]);
});

test("documents with a wrong frame give one clear finding", async () => {
  const frame = async (document: string) => rulesOf(await validate(document));
  assert.deepEqual(await frame(""), ["invalid-document-framing"]);
  assert.deepEqual(await frame(" \n\n"), ["invalid-document-framing"]);
  assert.deepEqual(await frame(`\n${META}`), []);
  const pretty = JSON.stringify(JSON.parse(META), null, 2);
  assert.deepEqual(await frame(pretty), ["invalid-document-framing"]);
  assert.deepEqual(await frame('{"type":'), ["invalid-json"]);
  assert.deepEqual(await frame('{"type":\n{"type":'), ["invalid-json"]);
  assert.deepEqual(await frame(`${META}\n{"type":5}`), ["schema-violation"]);
  // The stream goes on after an error on line 1.
  assert.deepEqual(await frame(`{"type":\n{"type":"extension"}`), [
    "invalid-json",
    "schema-violation",
  ]);
  // The first meta record decides the kind of the document, also after a wrong line 1.
  const event = { event_id: "1", timestamp, step: { source: "user" } };
  const line = JSON.stringify({ type: "event", trajectory_id: "t", event });
  assert.deepEqual(await frame(`5\n${TRAJECTORIES_META}\n${line}`), [
    "invalid-document-framing",
    "invalid-meta-header",
    "invalid-record-type",
  ]);
  // A later meta record does not change the kind.
  for (const first of [META, META.replace(',"document_type":"events"', ""), line]) {
    const rules = await frame(`${first}\n${TRAJECTORIES_META}\n${line}`);
    assert.ok(!rules.includes("invalid-record-type"), first);
  }
  await assert.rejects(validate('{"schema_version":"ATIF-v1.6"}'), /v1\.x/);
  await assert.rejects(validate('{\n"schema_version":"ATIF-v1.6"\n}'), /v1\.x/);
});

test("the limits apply", async () => {
  await assert.rejects(validate(META, { limits: { maxLineBytes: 10 } }), /over 10 bytes/);
});

test("too many findings stop the validation", async () => {
  const bomb = gzipSync(
    Buffer.concat([Buffer.from(`${META}\n`), Buffer.alloc(64 * 2 ** 20, "1\n")]),
  );
  await assert.rejects(validate(bomb), (error) => {
    assert.ok(error instanceof LimitExceededError);
    assert.equal(error.message, "line 100002: more than 100000 findings");
    return true;
  });
  const document = `${META}\n1\n2\n3\n`;
  assert.equal((await validate(document, { maxFindings: 3 })).length, 3);
  assert.equal((await validate(document, { maxFindings: Number.POSITIVE_INFINITY })).length, 3);
  await assert.rejects(validate(document, { maxFindings: 2 }), LimitExceededError);
  await assert.rejects(validate(document, { maxFindings: 0 }), RangeError);
});

test("an integer can have 4300 digits, as in the Python SDK", async () => {
  const document = (digits: number) =>
    `${META}\n{"type":"extension","extension":{"namespace":"a.b","data":{"x":-${"7".repeat(digits)}}}}\n`;
  assert.deepEqual(await validate(document(4300)), []);
  assert.deepEqual(rulesOf(await validate(document(4301))), ["invalid-json"]);
});

test("timestamps follow RFC 3339", () => {
  for (const text of [
    "2026-10-30T18:00:00Z",
    "2024-02-29t18:00:00.123456789z",
    "2026-10-30T18:00:00-08:30",
    "2016-12-31T23:59:60Z",
    "2017-01-01T05:29:60+05:30",
  ]) {
    assert.ok(parseTimestamp(text), text);
  }
  for (const text of [
    "2026-02-29T18:00:00Z",
    "2026-13-01T18:00:00Z",
    "2026-10-30T24:00:00Z",
    "2026-10-30 18:00:00Z",
    "2026-10-30T18:00:00",
    "2026-10-30T18:00:00+08",
    "2016-12-31T22:59:60Z",
    "2026-10-30T18:00:00Z\n",
  ]) {
    assert.equal(parseTimestamp(text), undefined, text);
  }
  assert.ok(isAfter("2026-10-30T18:00:00.000000002Z", "2026-10-30T18:00:00.000000001Z"));
  assert.ok(isAfter("2026-10-30T18:00:00-01:00", "2026-10-30T18:30:00Z"));
  assert.ok(!isAfter("2026-10-30T18:00:00.10Z", "2026-10-30T18:00:00.1Z"));
});

test("the checker agrees with Ajv on 10,000 changed records", () => {
  const random = createRandom(7);
  const pick = <T>(items: T[]) => items[Math.floor(random() * items.length)] as T;
  // The schemas are for ATIF-v2.0 only: they reject a newer minor version, and the rules do not.
  const records = [...validCases, ...invalidCases]
    .filter(({ id }) => !id.includes("forward-compat"))
    .flatMap(parseLines);
  const values = [
    ...[null, true, 0, -1, 1.5, 700, "", "x", "text", "agent", "search", [], {}, [null], { a: 1 }],
    ...["urn:sha256:zz", "2026-13-40T00:00:00Z", "2026-10-30T00:00:00Z"],
  ];

  const change = (record: Json): Json => {
    const copy = structuredClone(record);
    const places: [Json, string][] = [];
    const visit = (value: unknown) => {
      if (typeof value !== "object" || value === null) return;
      for (const [key, child] of Object.entries(value)) {
        places.push([value as Json, key]);
        visit(child);
      }
    };
    visit(copy);
    const [parent, key] = pick(places);
    const kind = random();
    if (kind < 0.25) {
      if (Array.isArray(parent)) parent.splice(Number(key), 1);
      else delete parent[key];
    } else if (kind < 0.5) {
      parent[key] = structuredClone(pick(values));
    } else if (kind < 0.7 && !Array.isArray(parent)) {
      parent[`extra_${Math.floor(random() * 9)}`] = 1;
    } else if (kind < 0.85 && !Array.isArray(parent)) {
      const [other, otherKey] = pick(places);
      parent[otherKey] = structuredClone(other[otherKey]);
    } else {
      const [other, otherKey] = pick(places);
      parent[key] = structuredClone(other[otherKey]);
    }
    return copy;
  };

  let invalidCount = 0;
  for (let index = 0; index < 10_000; index++) {
    const record = change(pick(records));
    const isValid = isValidForAjv(record);
    if (!isValid) invalidCount++;
    const text = JSON.stringify(record);
    assert.equal(checkSchema(record), isValid, text);
    // The rules must not hide an error of the schemas.
    if (!isValid && typeof record.type === "string") {
      assert.notEqual(errorsOf(checkOne(record)).length, 0, text);
    }
  }
  assert.ok(invalidCount > 3000 && invalidCount < 9900, `${invalidCount} invalid records`);
});

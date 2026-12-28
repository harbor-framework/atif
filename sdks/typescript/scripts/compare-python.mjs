#!/usr/bin/env node
// Compares the validator with the Python SDK, which is the reference.
//
//   node scripts/compare-python.mjs [--count 2000] [--seed 1]
//
// It changes the valid conformance cases at random, and compares the rules that have the severity
// ERROR. The same seed gives the same documents. It needs uv, so it does not run in CI.

import { spawn } from "node:child_process";
import path from "node:path";
import { text } from "node:stream/consumers";
import { parseArgs } from "node:util";
import { validate } from "../src/validate/index.ts";
import { createRandom, loadCases } from "../test/helpers.ts";

const PYTHON_DIR = path.resolve(import.meta.dirname, "../../python");
const PYTHON_SCRIPT = `
import json, sys
import atif
for line in sys.stdin:
    findings = atif.validate_bytes(json.loads(line).encode())
    print(json.dumps(sorted({f.rule_id for f in findings if f.severity == "ERROR"})))
`;

/**
 * The differences that we accept: in these cases the Python SDK does not follow the specification.
 *
 * An entry accepts a difference only for its rules, and only when the two validators agree on the
 * repaired document, which does not have the special case.
 */
const KNOWN_DIFFERENCES = [
  {
    reason: "Python does not accept a timestamp with more than 9 digits after the decimal point.",
    spec: "spec/v2.0/SPEC.md, line 129",
    rules: ["schema-violation"],
    repair: (lines) => lines.map((line) => line.replace(/(:\d\d\.\d{9})\d+/g, "$1")),
  },
  {
    reason: "Python applies a repeated event two times. Consolidation drops it.",
    spec: "spec/v2.0/SPEC.md, line 1102",
    rules: ["duplicate-action-id", "unresolved-action-ref"],
    repair: (lines, findings) => {
      const repeated = findLines(findings, "duplicate-event-id", "event.event_id");
      return lines.filter((_, index) => !repeated.has(index + 1));
    },
  },
  {
    reason: "Python goes back to the root for an unknown branch target. Consolidation goes on.",
    spec: "spec/v2.0/SPEC.md, line 1107",
    rules: ["duplicate-action-id", "unresolved-action-ref"],
    repair: (lines, findings) => {
      const wrong = findLines(findings, "invalid-branch", "event.branch.after_event_id");
      return lines.map((line, index) => {
        if (!wrong.has(index + 1)) return line;
        const record = parse(line);
        delete record.event.branch;
        return JSON.stringify(record);
      });
    },
  },
];

const IDS = ["event_id", "after_event_id", "action_id", "response_id", "trajectory_id"];
const ID_KEYS = new Set([...IDS, "session_id", "parent_trajectory_id"]);
const INTEGERS = [
  ...["2147483647", "2147483648", "-2147483649", "9007199254740992", "9007199254740993"],
  ...[
    "9223372036854775807",
    "9223372036854775808",
    "-9223372036854775809",
    "1e17",
    "1e19",
    "1e400",
  ],
];
const TIMESTAMPS = [
  ...["2026-10-30T10:00:00+05:30", "2026-10-30t10:00:00z", "2016-12-31T23:59:60Z"],
  ...["2026-02-30T10:00:00Z", "2026-10-30 10:00:00Z", "2026-10-30T10:00:00"],
  "2026-10-30T10:00:00.1234567891Z",
];
const VALUES = [
  ...[null, true, false, 0, 1, 2, -1, 1.5, "", "x", "1", "text", "agent", "user", "search"],
  ...["com.example.ext", "urn:sha256:zz", "ATIF-v2.0", "ATIF-v2.1", "ATIF-v1.0", [], {}, [null]],
  ...[["x"], { a: 1 }, { text: "x" }, { action_id: "a1" }, ...TIMESTAMPS],
];

/** Each function changes a list of records. It returns false when it finds nothing to change. */
const CHANGES = [
  function removeField(records, random) {
    const place = pickPlace(records, random);
    if (Array.isArray(place.parent)) place.parent.splice(place.key, 1);
    else delete place.parent[place.key];
  },
  function changeValue(records, random) {
    const { parent, key } = pickPlace(records, random);
    parent[key] = structuredClone(pick(VALUES, random));
  },
  function addField(records, random) {
    const { parent } = pickPlace(records, random, ({ parent }) => !Array.isArray(parent));
    // A name from another object is often a name that the schema knows.
    const { key } = pickPlace(records, random, ({ key }) => typeof key === "string");
    parent[random() < 0.3 ? "unknown" : key] = structuredClone(pick(VALUES, random));
  },
  function copyValue(records, random) {
    const from = pickPlace(records, random);
    const to = pickPlace(records, random, ({ key }) => key === from.key);
    to.parent[to.key] = copy(from.parent[from.key]);
  },
  function copyLine(records, random) {
    const record = copy(pick(records, random));
    if (random() < 0.5 && isObject(record.event)) record.event.event_id = `copy-${random()}`;
    records.splice(Math.floor(random() * (records.length + 1)), 0, record);
  },
  function moveLine(records, random) {
    const [record] = records.splice(Math.floor(random() * records.length), 1);
    records.splice(Math.floor(random() * (records.length + 1)), 0, record);
  },
  function removeLine(records, random) {
    records.splice(Math.floor(random() * records.length), 1);
  },
  function changeId(records, random) {
    const isId = ({ parent, key }) => ID_KEYS.has(key) && typeof parent[key] === "string";
    const place = pickPlace(records, random, isId);
    if (place === undefined) return false;
    const other = pickPlace(records, random, (item) => isId(item) && item.key === place.key);
    place.parent[place.key] = random() < 0.2 ? "other" : other.parent[other.key];
  },
  function changeBranch(records, random) {
    const events = records.filter(({ event }) => isObject(event) && "event_id" in event);
    if (events.length === 0) return false;
    const { event } = pick(events, random);
    const target = pick(events, random).event.event_id;
    event.branch = random() < 0.15 ? {} : { after_event_id: random() < 0.1 ? "none" : target };
  },
  function changeTimestamp(records, random) {
    const isTimestamp = ({ key }) => typeof key === "string" && /time(stamp)?$/.test(key);
    const place = pickPlace(records, random, isTimestamp);
    if (place === undefined) return false;
    place.parent[place.key] = pick(TIMESTAMPS, random);
  },
  function changeInteger(records, random) {
    const isInteger = ({ parent, key }) => Number.isInteger(parent[key]);
    const place = pickPlace(records, random, isInteger);
    if (place === undefined) return false;
    place.parent[place.key] =
      random() < 0.5 ? JSON.rawJSON(pick(INTEGERS, random)) : Math.floor(random() * 5);
  },
];

async function main() {
  const { values } = parseArgs({
    options: {
      count: { type: "string", default: "2000" },
      seed: { type: "string", default: "1" },
    },
  });
  const start = performance.now();
  const documents = createDocuments(Number(values.count), createRandom(Number(values.seed)));
  const items = await Promise.all(
    documents.map(async (item) => {
      const repaired = await repair(item.document);
      return { ...item, repaired, ours: await findErrorRules(item.document) };
    }),
  );
  const python = await runPython([
    ...items.map(({ document }) => document),
    ...items.map(({ repaired }) => repaired.document),
  ]);

  const counts = new Map(KNOWN_DIFFERENCES.map((entry) => [entry, 0]));
  const unknown = [];
  for (const [index, item] of items.entries()) {
    const different = [...new Set(item.ours).symmetricDifference(new Set(python[index]))];
    if (different.length === 0) continue;
    const { entries, document } = item.repaired;
    const oursRepaired = await findErrorRules(document);
    if (
      different.every((rule) => entries.some(({ rules }) => rules.includes(rule))) &&
      String(oursRepaired) === String(python[items.length + index])
    ) {
      for (const entry of entries) counts.set(entry, counts.get(entry) + 1);
    } else {
      unknown.push({ ...item, python: python[index] });
    }
  }

  const seconds = ((performance.now() - start) / 1000).toFixed(1);
  const invalidCount = python.slice(0, items.length).filter((rules) => rules.length > 0).length;
  console.log(`Compared ${items.length} documents in ${seconds} s.`);
  console.log(`${invalidCount} of them have an error for Python.`);
  for (const [{ reason, spec }, count] of counts) {
    console.log(`Known difference in ${count} documents: ${reason} See ${spec}.`);
  }
  for (const { id, changes, ours, python, document } of unknown.slice(0, 10)) {
    console.log(`\nDIFFERENCE in ${id}, changed with ${changes.join(", ")}`);
    console.log(`  ours:   ${ours}\n  Python: ${python}\n${document}`);
  }
  console.log(`${unknown.length === 0 ? "PASS" : "FAIL"}: ${unknown.length} unknown differences.`);
  if (unknown.length > 0) process.exitCode = 1;
}

function createDocuments(count, random) {
  const cases = [...loadCases("v2/events/valid"), ...loadCases("v2/trajectories/valid")];
  return Array.from({ length: count }, (_, index) => {
    const { id, input } = cases[index % cases.length];
    const records = input.toString().trim().split("\n").map(parse);
    const changes = [];
    for (let left = 1 + Math.floor(random() * 3); left > 0 && records.length > 0; left--) {
      const change = pick(CHANGES, random);
      if (change(records, random) !== false) changes.push(change.name);
    }
    return { id, changes, document: records.map((record) => JSON.stringify(record)).join("\n") };
  });
}

/** Removes the special cases of the known differences, and returns the entries that it used. */
async function repair(document) {
  const entries = [];
  let current = document;
  for (const entry of KNOWN_DIFFERENCES) {
    const repaired = entry.repair(current.split("\n"), await validate(current)).join("\n");
    if (repaired !== current) entries.push(entry);
    current = repaired;
  }
  return { document: current, entries };
}

function findLines(findings, ruleId, fieldPath) {
  const found = findings.filter((item) => item.rule_id === ruleId && item.field_path === fieldPath);
  return new Set(found.map(({ line }) => line));
}

async function findErrorRules(document) {
  const findings = await validate(document);
  const errors = findings.filter(({ severity }) => severity === "ERROR");
  return [...new Set(errors.map(({ rule_id }) => rule_id))].sort();
}

/** Starts Python one time for all documents. */
async function runPython(documents) {
  const args = ["run", "--directory", PYTHON_DIR, "--extra", "pydantic", "python", "-c"];
  const child = spawn("uv", [...args, PYTHON_SCRIPT], { stdio: ["pipe", "pipe", "inherit"] });
  const closed = new Promise((resolve, reject) => child.on("error", reject).on("close", resolve));
  child.stdin.end(documents.map((document) => `${JSON.stringify(document)}\n`).join(""));
  const [output, code] = await Promise.all([text(child.stdout), closed]);
  if (code !== 0) throw new Error(`Python stopped with the exit code ${code}`);
  return output.trim().split("\n").map(parse);
}

/** Picks a field or an array item, on each level of the records. */
function pickPlace(records, random, filter = () => true) {
  const places = [];
  const visit = (parent) => {
    if (typeof parent !== "object" || parent === null || JSON.isRawJSON(parent)) return;
    for (const key of Object.keys(parent)) {
      const place = { parent, key: Array.isArray(parent) ? Number(key) : key };
      if (filter(place)) places.push(place);
      visit(parent[key]);
    }
  };
  records.forEach(visit);
  return pick(places, random);
}

function pick(items, random) {
  return items[Math.floor(random() * items.length)];
}

/** Keeps the digits of large integers. */
function parse(json) {
  return JSON.parse(json, (_key, value, { source }) =>
    typeof value === "number" && !Number.isSafeInteger(value) ? JSON.rawJSON(source) : value,
  );
}

function copy(value) {
  return value === undefined ? undefined : parse(JSON.stringify(value));
}

function isObject(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

await main();

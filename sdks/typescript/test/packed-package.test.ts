import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, before, describe, test } from "node:test";
import { gzipSync } from "node:zlib";
import { validate } from "../src/validate/index.ts";
import { loadCases, readAll } from "./helpers.ts";

const PACKAGE_DIR = path.resolve(import.meta.dirname, "..");
const EXAMPLES_DIR = path.resolve(PACKAGE_DIR, "../../spec/v2.0/examples");

/** Replaces the network for the example that calls fetch. */
const FETCH_STUB = `
import fs from "node:fs";
globalThis.fetch = async (url) => new Response(fs.readFileSync(new URL(url).pathname.slice(1)));
`;

/** The TypeScript examples of README.md, by the heading above them. */
const examples = new Map(
  fs
    .readFileSync(path.join(PACKAGE_DIR, "README.md"), "utf8")
    .split(/^## /m)
    .flatMap((section) => {
      const heading = section.slice(0, section.indexOf("\n"));
      return [...section.matchAll(/^```ts\n(.*?)^```$/gms)].map(([, code = ""]) => [heading, code]);
    }) as [string, string][],
);

describe("a clean project with the packed package", () => {
  const project = fs.mkdtempSync(path.join(os.tmpdir(), "atif-packed-"));
  const inProject = (file: string) => path.join(project, file);

  /** Runs an example of README.md and returns the lines that it prints. */
  const runExample = (heading: string): string[] => {
    const code = examples.get(heading);
    assert.ok(code, `README.md has no example "${heading}"`);
    fs.writeFileSync(inProject("example.ts"), code);
    return run(process.execPath, ["--import", "./fetch.js", "example.ts"], project)
      .trimEnd()
      .split("\n");
  };

  before(() => {
    fs.writeFileSync(inProject("package.json"), '{"private": true, "type": "module"}');
    fs.writeFileSync(inProject("fetch.js"), FETCH_STUB);
    for (const file of ["session.atif.jsonl", "session.atif-e.jsonl"]) {
      const bytes = fs.readFileSync(path.join(EXAMPLES_DIR, file));
      fs.writeFileSync(inProject(file), bytes);
      fs.writeFileSync(inProject(`${file}.gz`), gzipSync(bytes));
    }
    run("npm", ["pack", "--silent", "--pack-destination", project], PACKAGE_DIR);
    const tarball = fs.readdirSync(project).find((file) => file.endsWith(".tgz"));
    run(
      "npm",
      ["install", "--silent", "--offline", "--no-audit", "--no-fund", `./${tarball}`],
      project,
    );
  });
  after(() => fs.rmSync(project, { recursive: true, force: true }));

  test("README.md has only the examples that run here", () => {
    assert.deepEqual(
      [...examples.keys()],
      [
        "Read a file in Node.js",
        "Read a `fetch` response in a browser",
        "Write a file",
        "Write live events",
        "Validate a file",
      ],
    );
  });

  test("has no dependencies, and has only the build, the README and the license", () => {
    const root = inProject("node_modules/atif");
    assert.deepEqual(fs.readdirSync(root).sort(), ["LICENSE", "README.md", "dist", "package.json"]);
    assert.deepEqual(fs.readdirSync(inProject("node_modules")).sort(), [
      ".package-lock.json",
      "atif",
    ]);
  });

  test("has types that accept the examples and the valid documents of the repository", () => {
    const files = [...examples.values()].map((code, index) => {
      const file = `types-${index}.ts`;
      fs.writeFileSync(inProject(file), code);
      return file;
    });
    fs.writeFileSync(inProject("documents.ts"), renderDocuments());
    files.push("documents.ts");
    const compilerOptions = {
      module: "NodeNext",
      target: "ES2022",
      strict: true,
      noEmit: true,
      typeRoots: [path.join(PACKAGE_DIR, "node_modules/@types")],
      types: ["node"],
    };
    fs.writeFileSync(inProject("tsconfig.json"), JSON.stringify({ compilerOptions, files }));
    const tsc = path.join(PACKAGE_DIR, "node_modules/.bin/tsc");
    const { status, stdout } = spawnSync(tsc, { cwd: project, encoding: "utf8" });
    assert.equal(stdout, "");
    assert.equal(status, 0);
  });

  test("reads a file", () => {
    assert.deepEqual(runExample("Read a file in Node.js"), [
      "1 user",
      "2 agent",
      "  tool call: Bash",
      "3 agent",
      "3 agent",
    ]);
  });

  test("reads a fetch response", () => {
    const ids = runExample("Read a `fetch` response in a browser");
    assert.deepEqual(
      ids,
      Array.from({ length: 8 }, (_, index) => `ev-${index}`),
    );
  });

  test("writes a file", async () => {
    runExample("Write a file");
    const bytes = fs.readFileSync(inProject("run.atif.jsonl.gz"));
    assert.deepEqual(await validate(bytes), []);
    const { records } = await readAll(bytes);
    assert.deepEqual(
      records.map((record) => record.type),
      ["meta", "trajectory", "step"],
    );
  });

  test("writes live events", async () => {
    runExample("Write live events");
    const bytes = fs.readFileSync(inProject("run.atif-e.jsonl"));
    assert.deepEqual(await validate(bytes), []);
    const { records } = await readAll(bytes);
    assert.deepEqual(
      records.map((record) => record.type),
      ["meta", "event"],
    );
  });

  test("validates a file", () => {
    assert.deepEqual(runExample("Validate a file"), ["valid"]);
  });
});

/** Returns the valid documents as TypeScript literals. The types are for ATIF v2.0 only. */
function renderDocuments(): string {
  const suites = ["v2/events/valid", "v2/trajectories/valid", "v2/consolidation", "v2/hydration"];
  const literals = [
    ...fs.readdirSync(EXAMPLES_DIR).map((file) => fs.readFileSync(path.join(EXAMPLES_DIR, file))),
    ...suites
      .flatMap(loadCases)
      .flatMap(({ input, expected, ...flags }) => [
        ...(flags.allow_invalid_input ? [] : [input]),
        ...(expected === undefined || flags.allow_invalid_output ? [] : [expected]),
      ]),
  ]
    .filter((document) => document.includes('"ATIF-v2.0"'))
    .map((document) => `[${document.toString().trim().split("\n").join(",\n")}],\n`);
  return `import type { AtifRecord } from "atif";
export const documents: AtifRecord[][] = [\n${literals.join("")}];\n`;
}

function run(command: string, args: string[], cwd: string): string {
  return execFileSync(command, args, { cwd, encoding: "utf8" });
}

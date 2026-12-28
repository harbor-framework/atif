# ATIF TypeScript SDK

TypeScript SDK for the [Agent Trajectory Interchange Format (ATIF)](../../spec/v2.0/SPEC.md) v2.0: types, a streaming reader, a writer and a validator. It has no runtime dependencies and uses web standard APIs only, so it runs in Node.js 22 or later and in browsers.

| Entry point     | Content                                                                                              |
| :-------------- | :--------------------------------------------------------------------------------------------------- |
| `atif`          | The types, `iterRecords`, `detectFormat`, `writeRecords`, `EventWriter`, `dumpRecord` and the errors |
| `atif/validate` | `validate` and the errors                                                                            |

## Install

This package is not on npm yet. **`atif` on npm is another package: do not run `npm install atif`.** Pack this one from a clone of this repository:

```bash
git clone https://github.com/harbor-framework/atif.git
(cd atif/sdks/typescript && npm ci && npm pack)
```

Then install the file in your own project, with the path to the clone:

```bash
npm install /path/to/atif/sdks/typescript/atif-0.0.0.tgz
```

## Read a file in Node.js

```ts
import { createReadStream } from "node:fs";
import { iterRecords } from "atif";

for await (const record of iterRecords(createReadStream("session.atif.jsonl"))) {
  if (record.type !== "step") continue;
  console.log(record.step.step_id, record.step.source);
  for (const action of record.step.actions ?? []) console.log("  tool call:", action.name);
}
```

The source is a string, a `Uint8Array`, a `ReadableStream` of bytes or an async iterable of bytes. The reader finds the document type and gzip data by itself. It also reads a gzip file that has several members, which the Python SDK writes when it continues a file. It yields each record as soon as its line is complete, so it can follow a live stream.

The reader is lenient and does not validate the records. It accepts, for example, a cut last line in an events document. Use the option `onFinding` to receive a report of what it repairs or skips. An empty line and a number in a string (`"seq":"12"`) give no report.

## Read a `fetch` response in a browser

```ts
import { iterRecords } from "atif";

const response = await fetch("https://example.com/session.atif-e.jsonl.gz");
if (!response.ok || response.body === null) throw new Error(`HTTP ${response.status}`);

const onFinding = ({ rule_id, line }: { rule_id: string; line?: number }) =>
  console.warn(rule_id, line);
for await (const record of iterRecords(response.body, { onFinding })) {
  if (record.type === "event") console.log(record.event.event_id);
}
```

## Write a file

```ts
import { createWriteStream } from "node:fs";
import { Writable } from "node:stream";
import { type AtifRecord, writeRecords } from "atif";

const records: AtifRecord[] = [
  { type: "meta", meta: { schema_version: "ATIF-v2.0", document_type: "trajectories" } },
  { type: "trajectory", trajectory_id: "run-1", trajectory: { agent: { name: "my-agent" } } },
  {
    type: "step",
    trajectory_id: "run-1",
    step: { step_id: 1, source: "user", content: [{ type: "text", text: "Hello" }] },
  },
];
await writeRecords(records, Writable.toWeb(createWriteStream("run.atif.jsonl.gz")), { gzip: true });
```

The sink is a `WritableStream` of bytes, and `writeRecords` closes it. A value that JSON cannot hold, for example `NaN`, is an `AtifEncodeError` that names the field. The writer does not validate the records.

## Write live events

```ts
import { createWriteStream } from "node:fs";
import { Writable } from "node:stream";
import { EventWriter } from "atif";

const sink = Writable.toWeb(createWriteStream("run.atif-e.jsonl"));
const writer = new EventWriter(sink, { autoSeq: true });
await writer.write({
  type: "event",
  trajectory_id: "run-1",
  event: {
    event_id: "event-1",
    timestamp: new Date().toISOString(),
    step: { source: "user", content: [{ text: "Hello" }] },
  },
});
await writer.close();
```

The writer adds the meta record. When `write` resolves, the sink has the record.

## Validate a file

```ts
import { createReadStream } from "node:fs";
import { validate } from "atif/validate";

const findings = await validate(createReadStream("session.atif.jsonl"));
const errors = findings.filter((finding) => finding.severity === "ERROR");
for (const { line, rule_id, message } of errors) {
  console.error(`line ${line}: ${rule_id}: ${message}`);
}
console.log(errors.length === 0 ? "valid" : "not valid");
```

Each finding names a rule of [`conformance/rules.json`](../../conformance/rules.json), with the same names as in the Python SDK. The validator is strict: it does not accept what the reader repairs or skips. Only a byte order mark, a lone surrogate and an empty line give no finding. It throws only when it cannot read the source, for example an ATIF v1.x document or a line above a limit. It does not generate code, so it runs in a page with a strict content security policy.

## Limits

| Option             | Default | Meaning                                                         |
| :----------------- | :------ | :-------------------------------------------------------------- |
| `maxLineBytes`     | 16 MiB  | The largest line, which the specification requires as a minimum |
| `maxDocumentBytes` | 512 MiB | The largest document                                            |

The option `maxFindings` of `validate` is the largest number of findings. The default is 100,000.

The limits of the size count the bytes after decompression. Input above a limit is a `LimitExceededError`. Change these limits with the option `limits` of `iterRecords`, `detectFormat` and `validate`, for example `{ limits: { maxDocumentBytes: Infinity } }` for a stream that does not end.

The reader keeps only the current line in memory. When line 1 is only the start of a JSON value, it keeps the full document, because it can be ATIF v1.x. The validator also keeps the identifiers of the document, and for a file with very many small records this can be 20 times the size of the file. Set a lower `maxDocumentBytes` when you validate files that you do not trust.

## Large integers

- In free-form JSON, for example in tool arguments, an integer outside ±(2^53 - 1) becomes a `BigInt`, so no digit is lost. `JSON.stringify` refuses a `BigInt`. Use `dumpRecord`, `writeRecords` or `EventWriter`, which write its digits. The reader and the validator refuse an integer with more than 4300 digits, as the Python SDK does. The writer has no such limit.
- In an integer field, for example `input_tokens`, such an integer is an error of the reader. All other values of an integer field are a `number`, also when the document has them as a string (`"1200"`).
- In a field for all numbers, for example `cost_usd`, such an integer becomes the nearest `number`.

## What this package does not do

- It does not read or convert ATIF v1.x documents. `detectFormat` recognizes them.
- It does not consolidate events into trajectories, and it does not hydrate documents.
- It does not convert the native logs of agents.
- It does not read Zstandard files or `.atif.tar.zst` archives, and it does not load or check blobs.

The [Python SDK](../python/README.md) has consolidation, hydration, migration and the adapters.

## Development

```bash
npm ci
npm run generate -- --check
npm run lint
npm run typecheck
npm test
npm run build
```

`npm run generate` writes `src/generated/` from `spec/v2.0/`. Do not edit these files by hand.

`npm test` runs each TypeScript example of this file.

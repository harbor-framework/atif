# ATIF TypeScript SDK

TypeScript SDK for the [Agent Trajectory Interchange Format (ATIF)](../../spec/v2.0/SPEC.md) v2.0. It has no runtime dependencies and uses web standard APIs only, so it runs in Node.js 22 or later and in browsers.

The package is not on npm yet.

| Entry point     | Content                                                   |
| :-------------- | :-------------------------------------------------------- |
| `atif`          | The types of ATIF v2.0                                    |
| `atif/validate` | The JSON Schemas of ATIF v2.0, without their descriptions |

## Read a document

```ts
import { createReadStream } from "node:fs";
import { iterRecords } from "atif";

for await (const record of iterRecords(createReadStream("session.atif-e.jsonl.gz"), {
  onFinding: (finding) => console.warn(finding.rule_id, finding.line),
})) {
  if (record.type === "event") console.log(record.event.event_id);
}
```

The source is a string, a `Uint8Array`, a `ReadableStream` of bytes (for example the body of a `fetch` response) or an async iterable of bytes. The reader finds gzip data by itself. It yields each record as soon as its line is complete, so it can follow a live stream. It does not validate the records.

An integer above 2^53 - 1 in free-form JSON, for example in tool arguments, becomes a `BigInt`. In a typed field, such an integer is an error.

## Development

```bash
npm ci
npm run generate -- --check
npm run lint
npm run typecheck
npm test
npm run build
```

`npm run generate` writes `src/generated/` and `test/generated/` from `spec/v2.0/`. Do not edit these files by hand.

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Readable } from "node:stream";
import { describe, test } from "node:test";
import { gzipSync } from "node:zlib";
import {
  AtifDecodeError,
  AtifError,
  type AtifRecord,
  detectFormat,
  dumpRecord,
  iterRecords,
  LimitExceededError,
  type ReadOptions,
  type Source,
  UnsupportedFormatError,
  UnsupportedVersionError,
} from "../src/index.ts";
import { validate } from "../src/validate/index.ts";
import {
  createRandom,
  loadCases,
  measureHeap,
  readAll,
  rulesOf,
  splitAtRandom,
} from "./helpers.ts";

const META = '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}';
const TRAJECTORIES_META = META.replace('"events"', '"trajectories"');
const BIG = "1234567890123456789";

function event(id: string, more = ""): string {
  return `{"type":"event","trajectory_id":"t","event":{"event_id":"${id}","timestamp":"2026-10-30T14:00:01Z"${more}}}`;
}

function bytesOf(text: string): Uint8Array {
  return new TextEncoder().encode(text);
}

function streamOf(chunks: Uint8Array[], onCancel = () => {}): ReadableStream<Uint8Array> {
  let index = 0;
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      const chunk = chunks[index++];
      if (chunk === undefined) controller.close();
      else controller.enqueue(chunk);
    },
    cancel: onCancel,
  });
}

/** A stream that gives the text and then stays open. */
function openStreamOf(text: string): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(bytesOf(text));
    },
  });
}

describe("conformance/v2/reader", () => {
  const cases = loadCases("v2/reader");
  test("there are 5 cases", () => assert.equal(cases.length, 5));
  for (const { id, rules, input, expected } of cases) {
    test(id, async () => {
      const { records, findings } = await readAll(input);
      assert.deepEqual(rulesOf(findings), rules.toSorted());
      const lines = (expected?.toString() ?? "").trimEnd().split("\n");
      const wanted = lines.map((line) => JSON.parse(line));
      // The reader does not make a meta record: the writer does.
      if (rules.includes("reader-headerless-stream")) wanted.shift();
      assert.deepEqual(records, wanted);
    });
  }
});

describe("sources", () => {
  const text = `${META}\n${event("é😀")}\n`;

  test("all kinds of sources give the same records", async () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "atif-")), "a.jsonl");
    fs.writeFileSync(file, text);
    const wanted = text
      .trimEnd()
      .split("\n")
      .map((line) => JSON.parse(line));
    const sources = [
      text,
      bytesOf(text),
      streamOf([bytesOf(text)]),
      fs.createReadStream(file, { highWaterMark: 7 }),
      Readable.toWeb(fs.createReadStream(file)),
      gzipSync(text),
    ];
    for (const source of sources) assert.deepEqual((await readAll(source)).records, wanted);
    fs.rmSync(path.dirname(file), { recursive: true });
  });

  test("a stream of strings is refused", async () => {
    const source = Readable.from([text]) as unknown as AsyncIterable<Uint8Array>;
    await assert.rejects(readAll(source), TypeError);
  });

  test("an early stop releases the source", async () => {
    let isCanceled = false;
    const source = streamOf([bytesOf(`${META}\n`), bytesOf(`${event("1")}\n`)], () => {
      isCanceled = true;
    });
    for await (const record of iterRecords(source)) {
      assert.equal(record.type, "meta");
      break;
    }
    assert.ok(isCanceled);

    const node = Readable.from([bytesOf("not json")]);
    await assert.rejects(readAll(node), AtifDecodeError);
    assert.ok(node.destroyed);
  });

  test("the reader does not wait for the source to stop", { timeout: 10_000 }, async () => {
    // The cancel() of one branch waits for the other branch, and the stream stays open.
    const [branch] = openStreamOf(text).tee();
    assert.equal((await detectFormat(branch)).kind, "v2_events");
  });

  test("the source is not locked after the end, a stop or an error", async () => {
    const run = async (read: (source: ReadableStream<Uint8Array>) => Promise<unknown>) => {
      const source = streamOf([bytesOf(text)]);
      await read(source).catch(() => {});
      return source.locked;
    };
    assert.equal(await run(readAll), false);
    assert.equal(await run(detectFormat), false);
    const stop = async (source: ReadableStream<Uint8Array>) => {
      for await (const _ of iterRecords(source)) break;
    };
    assert.equal(await run(stop), false);
    assert.equal(await run((source) => readAll(source, { limits: { maxLineBytes: 9 } })), false);
  });

  test("a source can use its buffer again", async () => {
    const wanted = (await readAll(text)).records;
    const bytes = bytesOf(text);
    for (const buffer of [new Uint8Array(50), Buffer.alloc(50)]) {
      async function* reuse() {
        for (let start = 0; start < bytes.length; start += buffer.length) {
          const part = bytes.subarray(start, start + buffer.length);
          buffer.set(part);
          yield buffer.subarray(0, part.length);
        }
      }
      assert.deepEqual((await readAll(reuse())).records, wanted);
    }
  });

  test("a Uint8Array source is not copied", async () => {
    const bytes = bytesOf(text.padEnd(32 * 2 ** 20));
    const before = process.memoryUsage().arrayBuffers;
    for await (const _ of iterRecords(bytes)) break;
    assert.ok(process.memoryUsage().arrayBuffers - before < 2 ** 20);
  });

  test("a stream that stays open gives each record before the next line starts", async () => {
    let controller: ReadableStreamDefaultController<Uint8Array> | undefined;
    const source = new ReadableStream<Uint8Array>({
      start(value) {
        controller = value;
      },
    });
    const records = iterRecords(source);
    for (const line of [META, event("1"), event("2")]) {
      controller?.enqueue(bytesOf(`${line}\n`));
      assert.deepEqual((await records.next()).value, JSON.parse(line));
    }
    controller?.close();
    assert.equal((await records.next()).done, true);
  });
});

test("the split of the bytes into chunks does not change the result", async () => {
  const documents = {
    all: [
      `\uFEFF${META}\r`,
      "",
      event("é😀中"),
      " \t\r",
      META,
      event("2", `,"seq":"12","extensions":{"a.b":{"n":${BIG},"s":"\\ud800"}}`),
      '{"type":"future","x":"😀"}',
      event("cut 😀").slice(0, -30),
    ].join("\n"),
    trajectories: `${TRAJECTORIES_META}\r\n{"type":"future"}\r\n${TRAJECTORIES_META.replace("meta", "é")}`,
  };
  const random = createRandom(20261228);
  for (const text of Object.values(documents)) {
    const plain = bytesOf(text);
    const gzip = gzipSync(plain);
    const cutGzip = gzipSync(plain, { level: 0 }).subarray(0, -40);
    const members = Buffer.concat([
      gzipSync(plain.subarray(0, 90)),
      gzipSync(plain.subarray(90)),
      Buffer.alloc(9),
    ]);
    const outcome = (source: Parameters<typeof readAll>[0]) =>
      readAll(source).catch((error) => ({ error: String(error) }));
    for (const bytes of [plain, gzip, members, cutGzip]) {
      const wanted = await outcome(bytes);
      if (bytes !== cutGzip) assert.deepEqual(wanted, await outcome(plain));
      for (let round = 0; round < 150; round++) {
        assert.deepEqual(await outcome(splitAtRandom(bytes, random)), wanted);
      }
      const single = Array.from(bytes, (byte) => Uint8Array.of(byte));
      assert.deepEqual(await outcome(streamOf(single)), wanted);
    }
  }
  const { findings, records } = await readAll(documents.all);
  assert.equal(records.length, 3);
  assert.deepEqual(rulesOf(findings), [
    "reader-repeated-meta",
    "reader-replaced-surrogate",
    "reader-skipped-unknown-record",
    "reader-stripped-bom",
    "reader-truncated-tail",
  ]);
});

describe("cut and invalid lines", () => {
  test("only the last line of an events document can be invalid", async () => {
    const wrongMeta = '{"type":"meta","meta":{}}';
    for (const tail of ['{"type":"ev', "not json\n", "not json\n\n", "12", wrongMeta]) {
      const { records, findings } = await readAll(`${META}\n${tail}`);
      assert.equal(records.length, 1);
      assert.deepEqual(
        findings.map(({ rule_id, line }) => [rule_id, line]),
        [["reader-truncated-tail", 2]],
      );
    }
    await assert.rejects(readAll(`${META}\nnot json\n${event("1")}\n`), { line: 2 });
    await assert.rejects(readAll(`${META}\n12\n`), { line: 2 });
    await assert.rejects(readAll(`${META}\n${wrongMeta}\n`), { line: 2 });
    await assert.rejects(readAll(`${TRAJECTORIES_META}\n{"type":"st`), { line: 2 });
  });

  test("invalid UTF-8 is an error", async () => {
    const source = Buffer.concat([
      bytesOf(`${META}\n{"type":"`),
      Uint8Array.of(0xff),
      bytesOf(`"}\n${event("1")}\n`),
    ]);
    await assert.rejects(readAll(source), { name: "AtifDecodeError", line: 2 });
  });

  test("a cut gzip file gives each complete line", async () => {
    const lines = [META, ...Array.from({ length: 3000 }, (_, id) => event(`${id * 7919}`))];
    const gzip = gzipSync(lines.join("\n"));
    const { records, findings } = await readAll(gzip.subarray(0, gzip.length >> 1));
    assert.ok(records.length > 1000);
    assert.deepEqual(rulesOf(findings), ["reader-truncated-tail"]);
    assert.equal(findings[0]?.line, records.length + 1);

    const trajectories = gzipSync(`${TRAJECTORIES_META}\n`.padEnd(5000));
    await assert.rejects(readAll(trajectories.subarray(0, -9)), AtifDecodeError);
  });

  test("a corrupt gzip file is an error", async () => {
    const gzip = gzipSync(`${META}\n${event("1")}\n`);
    const wrongChecksum = Buffer.from(gzip);
    wrongChecksum[gzip.length - 8] = (wrongChecksum[gzip.length - 8] ?? 0) ^ 1;
    await assert.rejects(readAll(wrongChecksum), /wrong checksum/);
    await assert.rejects(readAll(Buffer.concat([gzip, bytesOf("junk")])), /after the gzip/);
  });
});

test("a very deep record is an error with the line", async () => {
  const canonical = `${'{"multi":{"actions":['.repeat(5000)}{}${"]}}".repeat(5000)}`;
  const deep = event("1", `,"action":{"action_id":"a","canonical":${canonical}}`);
  await assert.rejects(readAll(`${META}\n${deep}\n${event("2")}\n`), {
    name: "AtifDecodeError",
    line: 2,
  });
});

describe("meta records", () => {
  test("a wrong document_type is an error that shows the value", async () => {
    const wrong = META.replace('"events"', BIG);
    await assert.rejects(detectFormat(wrong), { name: "UnsupportedFormatError", message: /12345/ });
    await assert.rejects(readAll(wrong), { name: "UnsupportedFormatError", message: /12345/ });
    await assert.rejects(readAll(wrong, { format: "v2_events" }), {
      name: "AtifDecodeError",
      message: /12345/,
    });
  });

  test("a repeated meta record must have the same version", async () => {
    const newer = META.replace("v2.0", "v2.1");
    await assert.rejects(readAll(`${META}\n${newer}\n`), { line: 2 });
    await assert.rejects(readAll(`${event("1")}\n${META}\n${newer}\n`), { line: 3 });
    await assert.rejects(readAll(`${TRAJECTORIES_META}\n${TRAJECTORIES_META}\n`), { line: 2 });
  });

  test("each minor version of ATIF v2 is accepted, and no other version", async () => {
    const newer = META.replace("v2.0", "v2.17");
    assert.deepEqual((await readAll(newer)).records, [JSON.parse(newer)]);
    await assert.rejects(readAll(META.replace("v2.0", "v3.0")), UnsupportedVersionError);
    await assert.rejects(readAll(META.replace("v2.0", "v2.01")), UnsupportedVersionError);
    await assert.rejects(readAll(META, { format: "v2_trajectories" }), AtifDecodeError);
  });
});

test("the option unknown", async () => {
  const text = `${META}\n{"type":"future","a":1}\n`;
  assert.equal((await readAll(text)).records.length, 1);
  const { records, findings } = await readAll(text, { unknown: "preserve" });
  assert.deepEqual(records[1], { type: "future", a: 1 });
  assert.deepEqual(findings, []);
  await assert.rejects(readAll(text, { unknown: "error" }), { line: 2 });
});

test("the type of the result has unknown records only when the options can preserve them", async () => {
  type Known = AsyncGenerator<AtifRecord, void, undefined>;
  const options: ReadOptions = {};
  const known: Known[] = [
    iterRecords(META),
    iterRecords(META, {}),
    iterRecords(META, { unknown: "skip" }),
    iterRecords(META, { unknown: "error" }),
  ];
  const wrap = (source: Source, more?: ReadOptions) => iterRecords(source, more);
  // @ts-expect-error The records can be unknown.
  known.push(wrap(META));
  // @ts-expect-error The records can be unknown.
  known.push(iterRecords(META, { unknown: "preserve" }));
  // @ts-expect-error The variable can have the value "preserve".
  known.push(iterRecords(META, options));
  for (const records of known) assert.equal((await Array.fromAsync(records)).length, 1);
});

describe("numbers", () => {
  const read = async (more: string) =>
    (await readAll(`${META}\n${event("1", more)}\n${event("2")}\n`)).records[1] as unknown as {
      event: { action: { arguments: Record<string, unknown> }; step: unknown };
    };

  test("a large integer in free-form JSON becomes a BigInt", async () => {
    const { event: read1 } = await read(
      `,"action":{"action_id":"a","arguments":{"n":${BIG},"m":[ -${BIG}],"s":"${BIG}","seq":"12","f":0.1234567890123456,"max":9007199254740991}}`,
    );
    const { arguments: args } = read1.action;
    assert.deepEqual(args, {
      n: 1234567890123456789n,
      m: [-1234567890123456789n],
      s: BIG,
      seq: "12",
      f: 0.1234567890123456,
      max: 9007199254740991,
    });
  });

  test("a large integer in a typed field is an error with the line and the field", async () => {
    for (const value of [BIG, `"${BIG}"`, "1e20"]) {
      await assert.rejects(read(`,"seq":${value}`), { line: 2, message: /event\.seq/ });
    }
    await assert.rejects(
      read(`,"step":{"source":"agent","metrics":{"prompt_token_ids":[1,${BIG}]}}`),
      /event\.step\.metrics\.prompt_token_ids\.1/,
    );
  });

  test("a large integer in a typed field for all numbers stays a number", async () => {
    const { event: read1 } = await read(
      `,"step":{"source":"agent","metrics":{"duration_ms":${BIG},"logprobs":[-${BIG}]}}`,
    );
    assert.deepEqual(read1.step, {
      source: "agent",
      metrics: { duration_ms: Number(BIG), logprobs: [-Number(BIG)] },
    });
  });

  test("an integer above the range of a double is an error in a typed field for all numbers", async () => {
    await assert.rejects(
      read(`,"step":{"source":"agent","metrics":{"duration_ms":${"9".repeat(400)}}}`),
      { name: "AtifDecodeError", line: 2, message: /event\.step\.metrics\.duration_ms/ },
    );
  });

  test("a number above the range of a double is an error", async () => {
    for (const value of ["1e400", "-1.5E+999", `${"9".repeat(400)}.5`]) {
      await assert.rejects(read(`,"extensions":{"a.b":{"n":${value}}}`), { line: 2 });
    }
  });

  test("an integer with more than 4300 digits is an error", async () => {
    const line = (digits: number) =>
      `{"type":"extension","extension":{"namespace":"a.b","data":{"x":${"7".repeat(digits)}}}}`;
    const { records } = await readAll(`${META}\n${line(4300)}\n`);
    assert.equal(dumpRecord(records[1] as AtifRecord), line(4300));
    await assert.rejects(readAll(`${META}\n${line(4301)}\n${event("1")}\n`), {
      name: "AtifDecodeError",
      message: "line 2: invalid JSON: an integer has more than 4300 digits",
    });
  });
});

test("a __proto__ key is only a key", async () => {
  const line = event("1", ',"extensions":{"__proto__":{"seq":"1","x":"\\ud800"}}');
  const { records } = await readAll(`${META}\n${line}\n`);
  const { extensions } = (records[1] as { event: { extensions: object } }).event;
  assert.deepEqual(Object.keys(extensions), ["__proto__"]);
  assert.equal(Object.getPrototypeOf(extensions), Object.prototype);
  assert.equal(JSON.stringify(extensions), '{"__proto__":{"seq":"1","x":"\uFFFD"}}');
});

test("a lone surrogate is replaced in each part of a record", async () => {
  const data = (text: string) => `{"${text}":["${text}",[{"a":"${text}"}],1,null]}`;
  const line = (text: string) =>
    `{"type":"extension","extension":{"namespace":"a.b","data":${data(text)}}}`;
  const { records, findings } = await readAll(`${META}\n${line("\\udc00")}\n${line("é")}`);
  assert.deepEqual(records.slice(1), [JSON.parse(line("\uFFFD")), JSON.parse(line("é"))]);
  assert.deepEqual(
    findings.map(({ rule_id, line }) => `${line} ${rule_id}`),
    ["2 reader-replaced-surrogate"],
  );
});

test("a string source with a lone surrogate gives a finding", async () => {
  const { records, findings } = await readAll(`${META}\n${event("\ud800")}\n`);
  assert.equal((records[1] as { event: { event_id: string } }).event.event_id, "\uFFFD");
  assert.deepEqual(rulesOf(findings), ["reader-replaced-surrogate"]);
});

describe("limits", () => {
  test("a line above the limit is an error, also before its end", async () => {
    const maxLineBytes = bytesOf(event("1")).length;
    const text = `\uFEFF${META}\n${event("1")}\r\n`;
    assert.equal((await readAll(text, { limits: { maxLineBytes } })).records.length, 2);
    await assert.rejects(
      readAll(text, { limits: { maxLineBytes: maxLineBytes - 1 } }),
      LimitExceededError,
    );

    let chunks = 0;
    const endless = (async function* () {
      for (;;) {
        chunks++;
        yield new Uint8Array(1000).fill(0x20);
      }
    })();
    await assert.rejects(readAll(endless, { limits: { maxLineBytes: 5000 } }), LimitExceededError);
    assert.ok(chunks < 8);
  });

  test("a long line in very small chunks does not use much more memory than the line", async () => {
    const line = bytesOf(`${META}\n${event("x".repeat(2_000_000))}\n`);
    async function* chunks() {
      for (let start = 0; start < line.length; start++) yield line.subarray(start, start + 1);
    }
    const before = process.memoryUsage().heapUsed;
    let peak = 0;
    let count = 0;
    async function* measured() {
      for await (const chunk of chunks()) {
        if (++count % 100_000 === 0) peak = Math.max(peak, process.memoryUsage().heapUsed - before);
        yield chunk;
      }
    }
    assert.equal((await readAll(measured())).records.length, 2);
    assert.ok(peak < 100 * 2 ** 20, `it used ${peak} bytes`);
  });

  test("the limit of the document counts each byte, also the last line ending", async () => {
    const text = `\uFEFF${META}\r\n`;
    for (const source of [text, gzipSync(text)]) {
      const maxDocumentBytes = bytesOf(text).length;
      for (const read of [readAll, detectFormat, validate]) {
        await read(source, { limits: { maxDocumentBytes } });
        await assert.rejects(
          read(source, { limits: { maxDocumentBytes: maxDocumentBytes - 1 } }),
          LimitExceededError,
        );
      }
    }
  });

  test("the default accepts a line of 16 MiB", async () => {
    const empty = event("1", ',"extensions":{"a.b":{"s":""}}');
    const line = empty.replace('""', `"${"x".repeat(16 * 1024 * 1024 - empty.length)}"`);
    assert.equal((await readAll(`${META}\n${line}\n`)).records.length, 2);
    await assert.rejects(readAll(`${META}\n${line} \n`), LimitExceededError);
  });

  test("a gzip file that grows above the limit stops early", async () => {
    // Each member has 1 MiB of empty lines, in about 1 KB.
    const member = gzipSync(new Uint8Array(1024 * 1024).fill(0x0a));
    let members = 0;
    const bomb = (async function* () {
      yield gzipSync(`${META}\n`);
      for (; ; members++) yield member;
    })();
    const limits = { maxDocumentBytes: 8 * 1024 * 1024 };
    await assert.rejects(readAll(bomb, { limits }), LimitExceededError);
    assert.equal(members, 7);
  });

  test("a limit must be more than 0", async () => {
    await assert.rejects(readAll(META, { limits: { maxLineBytes: 0 } }), RangeError);
  });
});

describe("a wrong start", () => {
  const starts = {
    "a record that is not a meta record": '{"type":"session","session_id":"s","session":{}}',
    "a line that is not JSON": "Bad gateway",
    "a damaged record": '{"type":"meta",,}',
  };
  for (const [name, start] of Object.entries(starts)) {
    test(`${name} is an error before the end of the stream`, async () => {
      let count = 0;
      async function* stream() {
        yield bytesOf(`${start}\n`);
        for (; count < 100; count++) yield bytesOf(`${event(`${count}`)}\n`);
      }
      for (const run of [() => readAll(stream()), () => detectFormat(stream())]) {
        count = 0;
        await assert.rejects(run, AtifError);
        assert.ok(count <= 1, `it read ${count} more lines`);
      }
    });
  }
});

test("a complete line 1 with a wrong number is an error before line 2", {
  timeout: 10_000,
}, async () => {
  const line = event("1", ',"extensions":{"a.b":{"n":1e400}}');
  for (const read of [readAll, detectFormat]) {
    await assert.rejects(read(openStreamOf(`${line}\n`)), {
      line: 1,
      message: /1e400 is too large/,
    });
  }
});

test("a document that starts as JSON on many lines uses little memory for each line", async () => {
  for (const run of [readAll, validate]) {
    let peak = 0;
    async function* lines() {
      yield bytesOf("{\n");
      for (let count = 0; count < 100; count++) {
        yield bytesOf("1\n".repeat(10_000));
        if (count % 20 === 19) peak = Math.max(peak, measureHeap());
      }
    }
    const before = measureHeap();
    await run(lines()).catch(() => {});
    assert.ok(peak - before < 20e6, `the heap grew by ${peak - before} bytes`);
  }
});

describe("detectFormat", () => {
  test("ATIF v2", async () => {
    assert.deepEqual(await detectFormat(gzipSync(META)), {
      kind: "v2_events",
      schemaVersion: "ATIF-v2.0",
      isHeaderless: false,
      compression: "gzip",
    });
    assert.equal((await detectFormat(TRAJECTORIES_META)).kind, "v2_trajectories");
    assert.deepEqual(await detectFormat(event("1")), {
      kind: "v2_events",
      isHeaderless: true,
      compression: "none",
    });
  });

  test("ATIF v1 on one line and on many lines", async () => {
    for (const { input } of loadCases("v1/valid")) {
      const value = JSON.parse(input.toString());
      for (const text of [
        input.toString(),
        JSON.stringify(value),
        JSON.stringify(value, null, 2),
      ]) {
        const { kind, schemaVersion } = await detectFormat(text);
        assert.deepEqual([kind, schemaVersion], ["v1_trajectory", value.schema_version]);
        await assert.rejects(readAll(text), UnsupportedFormatError);
      }
    }
  });

  test("ATIF v1 without a schema_version", async () => {
    const text = '{"agent":{"name":"a"},"steps":[]}';
    assert.deepEqual(await detectFormat(text), {
      kind: "v1_trajectory",
      isHeaderless: false,
      compression: "none",
    });
    await assert.rejects(readAll(text), UnsupportedFormatError);
    await assert.rejects(validate(text), UnsupportedFormatError);
  });

  test("only a version of ATIF is an unsupported version", async () => {
    await assert.rejects(detectFormat('{"schema_version":"ATIF-v3.0"}'), UnsupportedVersionError);
    await assert.rejects(detectFormat('{"schema_version":"1.0"}'), UnsupportedFormatError);
  });

  test("a document that is one JSON object with a version of ATIF v2 is not ATIF v1", async () => {
    const object = { schema_version: "ATIF-v2.0", steps: [] };
    for (const text of [JSON.stringify(object), JSON.stringify(object, null, 2)]) {
      await assert.rejects(detectFormat(text), {
        name: "UnsupportedFormatError",
        message: /one record on each line/,
      });
      assert.notDeepEqual(await validate(text), []);
    }
  });

  test("other input is an error", async () => {
    const zstd = Uint8Array.of(0x28, 0xb5, 0x2f, 0xfd, 0);
    const spread = JSON.stringify(JSON.parse(META), null, 2);
    for (const source of [zstd, "{}", "[]", spread, META.replace('"events"', '"other"')]) {
      await assert.rejects(detectFormat(source), UnsupportedFormatError);
      await assert.rejects(readAll(source), UnsupportedFormatError);
    }
    for (const source of ["", "\n \n", "hello", gzipSync("")]) {
      await assert.rejects(detectFormat(source), AtifDecodeError);
      await assert.rejects(readAll(source), AtifDecodeError);
    }
  });
});

import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { describe, test } from "node:test";
import {
  AtifEncodeError,
  type AtifRecord,
  type DocumentMeta,
  dumpRecord,
  type EventRecord,
  EventWriter,
  type WriteOptions,
  writeRecords,
} from "../src/index.ts";
import { loadCases, readAll, rulesOf } from "./helpers.ts";

const META: AtifRecord = {
  type: "meta",
  meta: { schema_version: "ATIF-v2.0", document_type: "events" },
};

function event(id: string, more: object = {}): EventRecord {
  return {
    type: "event",
    trajectory_id: "t",
    event: { event_id: id, timestamp: "2026-10-30T14:00:01Z", ...more },
  };
}

/** A sink that keeps its chunks, and that can wait or fail. */
function createSink(onWrite: (count: number) => void | Promise<void> = () => {}) {
  const chunks: Uint8Array[] = [];
  const state = { chunks, isClosed: false, abortReason: undefined as unknown };
  const stream = new WritableStream<Uint8Array>({
    async write(chunk) {
      await onWrite(chunks.length + 1);
      chunks.push(chunk);
    },
    close() {
      state.isClosed = true;
    },
    abort(reason) {
      state.abortReason = reason;
    },
  });
  return Object.assign(state, { stream, bytes: () => Buffer.concat(chunks) });
}

async function write(
  records: Parameters<typeof writeRecords>[0],
  options?: WriteOptions,
): Promise<Buffer> {
  const sink = createSink();
  await writeRecords(records, sink.stream, options);
  assert.ok(sink.isClosed);
  assert.ok(!sink.stream.locked);
  return sink.bytes();
}

describe("a read, a write and a second read give equal records", () => {
  const cases = [...loadCases("v2/events/valid"), ...loadCases("v2/trajectories/valid")];
  test("there are 21 cases", () => assert.equal(cases.length, 21));
  for (const { id, input } of cases) {
    test(id, async () => {
      // One case has a record of an unknown type, which the reader skips by default.
      const { records } = await readAll(input, { unknown: "preserve" });
      const lines = input.toString().trimEnd().split("\n");
      assert.deepEqual(
        records,
        lines.map((line) => JSON.parse(line)),
      );
      for (const gzip of [false, true]) {
        const second = await readAll(await write(records, { gzip }), { unknown: "preserve" });
        assert.deepEqual(second.records, records);
        assert.deepEqual(second.findings, []);
      }
    });
  }
});

test("the output of each conformance/v2/reader case is the expected file", async () => {
  for (const { id, input, expected } of loadCases("v2/reader")) {
    const { records } = await readAll(input);
    assert.equal((await write(records)).toString(), expected?.toString(), id);
  }
});

describe("dumpRecord", () => {
  const withArguments = (args: Record<string, unknown>) =>
    event("1", { action: { action_id: "a", arguments: args } });

  test("numbers keep their digits", async () => {
    const line = `{"type":"event","trajectory_id":"t","event":{"event_id":"1","timestamp":"2026-10-30T14:00:01Z","action":{"action_id":"a","arguments":{"n":1234567890123456789,"m":[-98765432109876543210],"z":-0,"f":1.5e-7}}}}`;
    const { records } = await readAll(`${line}\n`);
    assert.equal(dumpRecord(records[0] as AtifRecord), line);
  });

  test("a large number has its exact digits below 10^21, and an exponent above", async () => {
    // JSON.stringify writes 1000000000000000100 for the first number.
    const integers = [10 ** 18 + 128, -(2 ** 53), 2 ** 63, 123456789012345680000];
    const line = dumpRecord(withArguments({ numbers: [...integers, 1e21, -1.5e300] }));
    const digits =
      "1000000000000000128,-9007199254740992,9223372036854775808,123456789012345683968";
    assert.ok(line.includes(`[${digits},1e+21,-1.5e+300]`), line);
    const { records } = await readAll(`${line}\n`);
    const numbers = [...integers.map(BigInt), 1e21, -1.5e300];
    assert.deepEqual(records, [withArguments({ numbers })]);
  });

  test("a toJSON method on BigInt changes nothing", (t) => {
    const prototype = BigInt.prototype as { toJSON?: () => string };
    prototype.toJSON = function (this: bigint) {
      return `${this}`;
    };
    t.after(() => delete prototype.toJSON);
    assert.match(dumpRecord(withArguments({ n: 10n ** 20n })), /"n":100000000000000000000\}/);
  });

  test("the result is one line", () => {
    const line = dumpRecord(withArguments({ s: "a\nb\r\u2028", "k\n": 1 }));
    assert.doesNotMatch(line, /[\n\r]/);
  });

  test("a field with the value undefined is omitted", () => {
    assert.equal(dumpRecord(event("1", { seq: undefined })), dumpRecord(event("1")));
  });

  test("a value that JSON cannot hold is an error that names the field", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    const values: [unknown, RegExp][] = [
      [Number.NaN, /^event\.action\.arguments\.x\.1: cannot write NaN/],
      [Number.POSITIVE_INFINITY, /arguments\.x\.1: cannot write Infinity/],
      [undefined, /arguments\.x\.1: cannot write undefined/],
      [() => {}, /arguments\.x\.1: cannot write function/],
      [new Date(0), /arguments\.x\.1: cannot write an instance of Date/],
      [new Map(), /arguments\.x\.1: cannot write an instance of Map/],
      ["\ud800", /arguments\.x\.1: cannot write a string with a lone surrogate/],
      [{ "\udc00": 1 }, /a key with a lone surrogate/],
      [circular, /cannot write the record/],
    ];
    for (const [value, message] of values) {
      assert.throws(() => dumpRecord(withArguments({ x: [0, value] })), {
        name: "AtifEncodeError",
        message,
      });
    }
    const metrics = { cost_usd: Number.NaN };
    assert.throws(
      () => dumpRecord(event("1", { step: { source: "agent", metrics } })),
      /^AtifEncodeError: event\.step\.metrics\.cost_usd:/,
    );
  });

  test("a __proto__ key stays", async () => {
    const args = JSON.parse('{"__proto__":{"a":1}}');
    assert.match(dumpRecord(withArguments(args)), /"arguments":\{"__proto__":\{"a":1\}\}/);
  });
});

describe("writeRecords", () => {
  function* endless() {
    yield META;
    for (let id = 0; ; id++) yield event(String(Math.sin(id)));
  }

  test("gunzip opens the gzip output", async () => {
    const records = [META, event("1"), event("é😀")];
    const text = execFileSync("gunzip", ["-c"], { input: await write(records, { gzip: true }) });
    assert.equal(text.toString(), (await write(records)).toString());
  });

  test("it checks the place of the meta record", async () => {
    const session = { type: "session", session_id: "s", session: {} } as const;
    for (const records of [[], [session], [META, META], [event("1"), META]]) {
      for (const gzip of [false, true]) {
        const sink = createSink();
        await assert.rejects(writeRecords(records, sink.stream, { gzip }), AtifEncodeError);
        assert.ok(!sink.isClosed);
        assert.ok(!sink.stream.locked);
        assert.notEqual(sink.abortReason, undefined);
      }
    }
  });

  test("a locked sink is an error at once", { timeout: 10_000 }, async () => {
    for (const gzip of [false, true]) {
      const { stream } = createSink();
      stream.getWriter();
      await assert.rejects(writeRecords(endless(), stream, { gzip }), TypeError);
    }
  });

  test("an error of the records or of the sink is reported", { timeout: 10_000 }, async () => {
    for (const gzip of [false, true]) {
      const broken = (async function* () {
        yield META;
        throw new Error("no more records");
      })();
      const sink = createSink();
      await assert.rejects(writeRecords(broken, sink.stream, { gzip }), /no more records/);
      assert.ok(!sink.isClosed);
      assert.ok(!sink.stream.locked);

      const full = createSink(() => {
        throw new Error("disk full");
      });
      await assert.rejects(writeRecords(endless(), full.stream, { gzip }), /disk full/);
      assert.ok(!full.stream.locked);
    }
  });
});

describe("EventWriter", () => {
  test("the sink has each event before the next call returns", async () => {
    const sink = createSink(() => new Promise((resolve) => setImmediate(resolve)));
    const writer = new EventWriter(sink.stream, { meta: { create_time: "2026-10-30T14:00:00Z" } });
    for (const id of ["1", "2", "3"]) {
      await writer.write(event(id));
      const { records, findings } = await readAll(sink.bytes());
      assert.deepEqual(records.at(-1), event(id));
      assert.equal(records.length, Number(id) + 1);
      assert.deepEqual(findings, []);
    }
    await writer.write({ type: "extension", extension: { namespace: "a.b", data: {} } });
    await writer.close();
    assert.ok(sink.isClosed);
    assert.ok(!sink.stream.locked);
    const { records } = await readAll(sink.bytes());
    assert.deepEqual(records[0], {
      type: "meta",
      meta: {
        schema_version: "ATIF-v2.0",
        document_type: "events",
        create_time: "2026-10-30T14:00:00Z",
      },
    });
    assert.equal(records.length, 5);
  });

  test("autoSeq numbers the events, also for calls without await", async () => {
    const sink = createSink();
    const writer = new EventWriter(sink.stream, { autoSeq: true, startSeq: 5 });
    const first = event("1");
    const invalid = event("x", { extensions: { "a.b": { n: Number.NaN } } });
    await Promise.all([
      writer.write(first),
      assert.rejects(writer.write(invalid), AtifEncodeError),
      writer.write(event("2")),
      writer.write(event("3", { seq: 9 })),
      writer.write(event("4")),
    ]);
    await writer.close();
    assert.equal(first.event.seq, undefined);
    const { records } = await readAll(sink.bytes());
    assert.deepEqual(
      records.flatMap((record) => (record.type === "event" ? [record.event.seq] : [])),
      [5, 6, 9, 10],
    );
  });

  test("autoSeq refuses a number that is not safe", async () => {
    const sink = createSink();
    const startSeq = Number.MAX_SAFE_INTEGER;
    const writer = new EventWriter(sink.stream, { autoSeq: true, startSeq });
    await writer.write(event("1"));
    await assert.rejects(writer.write(event("2")), AtifEncodeError);
    await writer.close();
    assert.deepEqual((await readAll(sink.bytes())).records.slice(1), [
      event("1", { seq: startSeq }),
    ]);
  });

  test("the option meta gives only the time and the extensions", async () => {
    const sink = createSink();
    const more = { create_time: "2026-10-30T14:00:00Z", extensions: { "a.b": {} } };
    // The meta record of another document.
    const meta: DocumentMeta = {
      ...more,
      schema_version: "ATIF-v2.0",
      document_type: "trajectories",
      manifest: { sessions: [{ type: "session", session_id: "s", session: {} }] },
    };
    await new EventWriter(sink.stream, { meta }).close();
    const { records } = await readAll(sink.bytes());
    assert.deepEqual(records, [{ type: "meta", meta: { ...META.meta, ...more } }]);
  });

  test("it refuses records that an events document cannot have", async () => {
    const sink = createSink();
    const writer = new EventWriter(sink.stream);
    const { event: inner } = event("1");
    const session = { ...inner, session: {} };
    const records: object[] = [
      META,
      { type: "step", trajectory_id: "t", step: { source: "user" } },
      { type: "event", trajectory_id: "t" },
      { type: "event", event: inner },
      { type: "event", trajectory_id: "t", event: session },
      { type: "event", session_id: "s", trajectory_id: "t", event: session },
      event("1", { seq: 1.5 }),
      event("1", { seq: null }),
    ];
    const autoSeq = new EventWriter(createSink().stream, { autoSeq: true });
    await assert.rejects(autoSeq.write(event("1", { seq: null })), AtifEncodeError);
    for (const record of records) {
      await assert.rejects(writer.write(record as EventRecord), AtifEncodeError);
    }
    await writer.write({ type: "event", session_id: "s", event: session });
    await writer.close();
    assert.equal((await readAll(sink.bytes())).records.length, 2);
    assert.throws(() => new EventWriter(createSink().stream, { startSeq: 0 }), RangeError);
  });

  test("an error of the sink is reported", async () => {
    const sink = createSink((count) => {
      if (count > 0) throw new Error("disk full");
    });
    const writer = new EventWriter(sink.stream);
    await assert.rejects(writer.write(event("1")), /disk full/);
    await assert.rejects(writer.close());
    assert.ok(!sink.stream.locked);
  });
});

test("the reader accepts events without a meta record, and the writer adds it", async () => {
  const output = await write([event("1")]);
  const { records, findings } = await readAll(output);
  assert.deepEqual(records, [META, event("1")]);
  assert.deepEqual(rulesOf(findings), []);
});

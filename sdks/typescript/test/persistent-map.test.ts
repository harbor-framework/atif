import assert from "node:assert/strict";
import { test } from "node:test";
import { PersistentMap } from "../src/validate/persistent-map.ts";
import { createRandom } from "./helpers.ts";

test("each version keeps its own content, as a copied Map does", () => {
  const random = createRandom(1);
  const versions = [{ map: new PersistentMap<number>(), wanted: new Map<number, number>() }];
  for (let value = 1; value <= 500; value++) {
    const base = versions[Math.floor(random() * versions.length)] as (typeof versions)[number];
    const key = Math.floor(random() * (random() < 0.5 ? 20 : 5000));
    const isRemoved = random() < 0.3;
    const wanted = new Map(base.wanted);
    if (isRemoved) wanted.delete(key);
    else wanted.set(key, value);
    versions.push({ map: base.map.set(key, isRemoved ? undefined : value), wanted });
  }
  for (const { map, wanted } of versions) {
    for (let key = 0; key < 5000; key++) assert.equal(map.get(key), wanted.get(key));
    const visited: number[] = [];
    map.visitNew(new WeakSet(), (value) => visited.push(value));
    assert.deepEqual(visited.sort(), [...wanted.values()].sort());
  }
});

test("visitNew skips the nodes that it has already seen", () => {
  const seen = new WeakSet<object>();
  const visit = (map: PersistentMap<number>) => {
    let count = 0;
    map.visitNew(seen, () => count++);
    return count;
  };
  let map = new PersistentMap<number>();
  for (let key = 0; key < 1000; key++) map = map.set(key, key);
  assert.equal(visit(map), 1000);
  assert.equal(visit(map), 0);
  assert.ok(visit(map.set(500, 1)) <= 8);
});

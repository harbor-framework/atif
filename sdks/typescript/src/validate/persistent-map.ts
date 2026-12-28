const NO_CHILDREN = Array<undefined>(8).fill(undefined);

/**
 * A map from integers that never changes: `set` returns a new map, which shares almost all of its
 * parts with the old one. Thus each event can keep its own state, and a branch can go back to it.
 *
 * It is a tree of maps. A map holds the value of the key 0. For another key, the lowest 3 bits choose
 * one of the 8 children, and the child holds the value at the other bits of the key.
 */
export class PersistentMap<Value> {
  readonly #value: Value | undefined;
  readonly #children: readonly (PersistentMap<Value> | undefined)[];

  constructor(
    value?: Value,
    children: readonly (PersistentMap<Value> | undefined)[] = NO_CHILDREN,
  ) {
    this.#value = value;
    this.#children = children;
  }

  get(key: number): Value | undefined {
    return key === 0 ? this.#value : this.#children[key & 7]?.get(key >>> 3);
  }

  /** The value undefined removes the key. */
  set(key: number, value: Value | undefined): PersistentMap<Value> {
    if (value === undefined && this.get(key) === undefined) return this;
    if (key === 0) return new PersistentMap(value, this.#children);
    const children = this.#children.slice();
    const child = children[key & 7] ?? new PersistentMap<Value>();
    children[key & 7] = child.set(key >>> 3, value);
    return new PersistentMap(this.#value, children);
  }

  /** Calls `visit` for the values in parts that are not in `seen`, and adds the parts to it. */
  visitNew(seen: WeakSet<object>, visit: (value: Value) => void): void {
    if (seen.has(this)) return;
    seen.add(this);
    if (this.#value !== undefined) visit(this.#value);
    for (const child of this.#children) child?.visitNew(seen, visit);
  }
}

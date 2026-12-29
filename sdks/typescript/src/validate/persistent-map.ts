const NO_CHILDREN = Array<undefined>(8).fill(undefined);

/**
 * A map from integers that never changes: `set` returns a new map, which shares almost all of its
 * parts with the old one. Thus each event can keep its own state, and a branch can go back to it.
 *
 * It is a tree. The root holds the value of the key 0. The node of another key is a child of the node
 * of `key >>> 3`, so keys that follow each other share almost all of their way.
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
    return this.#find(key).#value;
  }

  /** The value undefined removes the key. */
  set(key: number, value: Value | undefined): PersistentMap<Value> {
    if (this.get(key) === value) return this;
    let node = new PersistentMap(value, this.#find(key).#children);
    for (let at = key; at !== 0; at >>>= 3) {
      const parent = this.#find(at >>> 3);
      node = new PersistentMap(parent.#value, parent.#children.with(at & 7, node));
    }
    return node;
  }

  /** Calls `visit` for the values in parts that are not in `seen`, and adds the parts to it. */
  visitNew(seen: WeakSet<object>, visit: (value: Value) => void): void {
    if (seen.has(this)) return;
    seen.add(this);
    if (this.#value !== undefined) visit(this.#value);
    for (const child of this.#children) child?.visitNew(seen, visit);
  }

  /** Returns the node of a key, or an empty one. */
  #find(key: number): PersistentMap<Value> {
    if (key === 0) return this;
    return this.#find(key >>> 3).#children[key & 7] ?? new PersistentMap();
  }
}

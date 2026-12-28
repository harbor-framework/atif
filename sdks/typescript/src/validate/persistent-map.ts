const BITS = 3;
const SIZE = 1 << BITS;
const MASK = SIZE - 1;

/** A node has SIZE places at most. A place holds a value (at shift 0) or another node. */
type Node = readonly unknown[];

/**
 * A map from integers that never changes: `set` returns a new map, which shares almost all of its
 * nodes with the old one. Thus each event can keep its own state, and a branch can go back to it.
 *
 * The keys must be small integers from 0, for example the numbers that a counter gives.
 */
export class PersistentMap<Value extends object | number> {
  readonly #root: Node;
  readonly #shift: number;

  constructor(root: Node = [], shift = 0) {
    this.#root = root;
    this.#shift = shift;
  }

  get(key: number): Value | undefined {
    if (key >>> this.#shift >= SIZE) return undefined;
    let place: unknown = this.#root;
    for (let shift = this.#shift; shift >= 0 && place !== undefined; shift -= BITS) {
      place = (place as Node)[(key >>> shift) & MASK];
    }
    return place as Value | undefined;
  }

  /** The value undefined removes the key. */
  set(key: number, value: Value | undefined): PersistentMap<Value> {
    if (value === undefined && this.get(key) === undefined) return this;
    let root = this.#root;
    let shift = this.#shift;
    for (; key >>> shift >= SIZE; shift += BITS) root = [root];
    return new PersistentMap(replace(root, shift, key, value), shift);
  }

  /** Calls `visit` for the values in nodes that are not in `seen`, and adds the nodes to it. */
  visitNew(seen: WeakSet<object>, visit: (value: Value) => void): void {
    const visitNode = (node: Node, shift: number) => {
      if (seen.has(node)) return;
      seen.add(node);
      for (const place of node) {
        if (place === undefined) continue;
        if (shift === 0) visit(place as Value);
        else visitNode(place as Node, shift - BITS);
      }
    };
    visitNode(this.#root, this.#shift);
  }
}

function replace(node: Node, shift: number, key: number, value: unknown): Node {
  const index = (key >>> shift) & MASK;
  const copy = [...node];
  while (copy.length <= index) copy.push(undefined);
  copy[index] =
    shift === 0
      ? value
      : replace((node[index] as Node | undefined) ?? [], shift - BITS, key, value);
  return copy;
}

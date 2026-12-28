import type { Report } from "./record-rules.ts";

/** A trajectory names its parent on this line. */
export interface ParentLink {
  parentId: string;
  line: number;
}

/**
 * Reports each cycle one time. Returns the trajectories that are in a cycle.
 *
 * @param place The place of the trajectory in a record.
 */
export function checkCycles(
  links: Map<string, ParentLink>,
  place: string,
  report: Report,
): Set<string> {
  const inCycle = new Set<string>();
  const done = new Set<string>();
  for (const start of links.keys()) {
    const chain = new Set<string>();
    let id = start;
    for (let link = links.get(id); link !== undefined; link = links.get(id)) {
      if (done.has(id) || chain.has(id)) break;
      chain.add(id);
      id = link.parentId;
    }
    if (chain.has(id)) {
      const ids = [...chain];
      const cycle = ids.slice(ids.indexOf(id));
      for (const member of cycle) inCycle.add(member);
      reportCycle(cycle, links, place, report);
    }
    for (const member of chain) done.add(member);
  }
  return inCycle;
}

function reportCycle(
  cycle: string[],
  links: Map<string, ParentLink>,
  place: string,
  report: Report,
): void {
  const lineOf = (id: string) => (links.get(id) as ParentLink).line;
  const first = cycle.reduce((a, b) => (lineOf(b) < lineOf(a) ? b : a));
  report({
    rule_id: "lineage-cycle",
    severity: "ERROR",
    message: `The parent trajectories are in a cycle: ${[...cycle, cycle[0]].join(" -> ")}.`,
    line: lineOf(first),
    trajectory_id: first,
    field_path: `${place}.parent_trajectory_id`,
  });
}

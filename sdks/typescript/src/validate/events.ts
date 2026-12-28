import type { Finding } from "../findings.ts";
import { isObject, type JsonObject } from "../json.ts";
import { checkCycles, type ParentLink } from "./lineage.ts";
import type { Report } from "./record-rules.ts";
import { StepState } from "./step-state.ts";
import { getId, getInteger } from "./values.ts";

/** The events of one trajectory, or the session events of one session. */
interface Scope {
  eventIds: Set<string>;
  steps: StepState;
}

type Details = Omit<Finding, "rule_id" | "severity" | "message">;

/** The rules about the order, the identity and the branches of the events of a document. */
export class EventsRules {
  readonly #report: Report;
  readonly #sessions = new Map<string, Scope>();
  readonly #trajectories = new Map<string, Scope>();
  readonly #parents = new Map<string, ParentLink>();
  #lastSeq: number | bigint = 0;

  constructor(report: Report) {
    this.#report = report;
  }

  check(record: JsonObject, line: number): void {
    const { event } = record;
    if (record.type !== "event" || !isObject(event)) return;
    const id = getId(record.trajectory_id);
    const details = { line, ...(id !== undefined && { trajectory_id: id }) };
    this.#checkSeq(event.seq, details);

    const sessionId = Object.hasOwn(event, "session") ? getId(record.session_id) : undefined;
    if (sessionId !== undefined) {
      this.#checkEventId(event, getScope(this.#sessions, sessionId), details);
    } else if (id !== undefined) {
      this.#checkTrajectoryEvent(event, id, details);
    }
  }

  finish(): void {
    for (const [id, { steps }] of this.#trajectories) {
      for (const { actionId, index, line } of steps.findUnresolved()) {
        this.#error("unresolved-action-ref", `The step has no action "${actionId}".`, {
          line,
          trajectory_id: id,
          action_id: actionId,
          field_path: `event.step.content[${index}].action_id`,
        });
      }
    }
    checkCycles(this.#parents, "event.trajectory", this.#report);
  }

  /** The numbers can have more digits than a number holds: then they are BigInts. */
  #checkSeq(value: unknown, details: Details): void {
    const seq = getInteger(value);
    // The record rules report a number out of the range.
    if (seq === undefined || seq < 1 || seq >= 2n ** 63n) return;
    if (seq < this.#lastSeq) {
      const message = `The seq ${seq} is lower than ${this.#lastSeq}, an earlier seq.`;
      this.#error("schema-violation", message, { ...details, field_path: "event.seq" });
    } else {
      this.#lastSeq = seq;
    }
  }

  #checkTrajectoryEvent(event: JsonObject, id: string, details: Details & { line: number }): void {
    const scope = getScope(this.#trajectories, id);
    const { branch, trajectory } = event;
    const targetId = isObject(branch) ? getId(branch.after_event_id) : undefined;
    if (targetId !== undefined && !scope.steps.has(targetId)) {
      const message = `The trajectory has no earlier step, action or branch event "${targetId}".`;
      const field_path = "event.branch.after_event_id";
      this.#error("invalid-branch", message, { ...details, field_path });
    }
    // Consolidation ignores the second event with the same event_id.
    if (!this.#checkEventId(event, scope, details)) return;

    const parentId = isObject(trajectory) ? getId(trajectory.parent_trajectory_id) : undefined;
    if (parentId !== undefined) this.#parents.set(id, { parentId, line: details.line });
    for (const { actionId, index } of scope.steps.apply(event, details.line)) {
      this.#error("duplicate-action-id", `Two steps declare the action "${actionId}".`, {
        ...details,
        action_id: actionId,
        field_path: `event.step.actions[${index}].action_id`,
      });
    }
  }

  /** Returns false when the event is a duplicate. */
  #checkEventId(event: JsonObject, { eventIds }: Scope, details: Details): boolean {
    const eventId = getId(event.event_id);
    if (eventId === undefined) return true;
    if (!eventIds.has(eventId)) {
      eventIds.add(eventId);
      return true;
    }
    this.#report({
      rule_id: "duplicate-event-id",
      severity: "WARNING",
      message: `The event "${eventId}" is there two times. Consolidation uses the first one.`,
      ...details,
      field_path: "event.event_id",
    });
    return false;
  }

  #error(rule_id: string, message: string, details: Details): void {
    this.#report({ rule_id, severity: "ERROR", message, ...details });
  }
}

function getScope(scopes: Map<string, Scope>, id: string): Scope {
  let scope = scopes.get(id);
  if (scope === undefined) {
    scope = { eventIds: new Set(), steps: new StepState() };
    scopes.set(id, scope);
  }
  return scope;
}

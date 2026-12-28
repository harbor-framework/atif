import type { Finding } from "../findings.ts";
import { isObject, type JsonObject } from "../json.ts";
import { checkCycles, type ParentLink } from "./lineage.ts";
import type { Report } from "./record-rules.ts";
import { isAfter, parseTimestamp } from "./timestamp.ts";
import { findActionIds, getId, getInteger } from "./values.ts";

/** What the rules keep of a trajectory: identifiers and counters, and not the steps. */
interface TrajectoryState {
  line: number;
  sessionId: string | undefined;
  parentId: string | undefined;
  parentStepId: number | undefined;
  /** The trajectory does not repeat the steps of its parent. */
  isDelta: boolean;
  declaredCount: number | undefined;
  declaredFirst: number | undefined;
  stepCount: number;
  firstStep: { id: number; line: number } | undefined;
  lastStepId: number | undefined;
  /** The last step before the first gap. */
  lastContiguousId: number | undefined;
  hasGap: boolean;
  lastStartTime: string | undefined;
  actionIds: Set<string>;
}

type Details = Omit<Finding, "rule_id" | "severity" | "message">;

/** The rules about the order, the identity and the lineage of the records of a document. */
export class TrajectoriesRules {
  readonly #report: Report;
  readonly #sessions = new Set<string>();
  readonly #sessionsWithTrajectory = new Set<string>();
  readonly #trajectories = new Map<string, TrajectoryState>();
  readonly #parents = new Map<string, ParentLink>();

  constructor(report: Report) {
    this.#report = report;
  }

  check(record: JsonObject, line: number): void {
    const sessionId = getId(record.session_id);
    const id = getId(record.trajectory_id);
    if (record.type === "session" && sessionId !== undefined) {
      this.#checkSession(sessionId, line);
    } else if (record.type === "trajectory") {
      if (sessionId !== undefined) this.#sessionsWithTrajectory.add(sessionId);
      if (id !== undefined) this.#checkTrajectory(record, id, sessionId, line);
    } else if (record.type === "step" && id !== undefined) {
      this.#checkStepRecord(record, id, sessionId, line);
    }
  }

  finish(): void {
    for (const [id, state] of this.#trajectories) {
      if (state.declaredCount === undefined || state.declaredCount === state.stepCount) continue;
      this.#error(
        "step-count-mismatch",
        `The step_count is ${state.declaredCount}, and the document has ${state.stepCount} steps.`,
        { line: state.line, trajectory_id: id, field_path: "trajectory.step_count" },
      );
    }
    this.#checkInheritedSteps(checkCycles(this.#parents, "trajectory", this.#report));
  }

  #checkSession(id: string, line: number): void {
    const details = { line, field_path: "session_id" };
    if (this.#sessions.has(id)) {
      this.#error("duplicate-record-id", `The session "${id}" is there two times.`, details);
    }
    if (this.#sessionsWithTrajectory.has(id)) {
      const message = `The session "${id}" must come before its trajectories.`;
      this.#error("session-after-trajectory", message, details);
    }
    this.#sessions.add(id);
  }

  #checkTrajectory(
    record: JsonObject,
    id: string,
    sessionId: string | undefined,
    line: number,
  ): void {
    if (this.#trajectories.has(id)) {
      this.#error("duplicate-record-id", `The trajectory "${id}" is there two times.`, {
        line,
        trajectory_id: id,
        field_path: "trajectory_id",
      });
      return;
    }
    const trajectory = isObject(record.trajectory) ? record.trajectory : {};
    const error = (rule: string, message: string, field: string) =>
      this.#error(rule, message, { line, trajectory_id: id, field_path: `trajectory.${field}` });

    const parentId = getId(trajectory.parent_trajectory_id);
    const isDelta = trajectory.parent_steps_excluded === true;
    const declaredCount = toNumber(trajectory.step_count);
    if (!Object.hasOwn(trajectory, "parent_trajectory_id")) {
      const { ancestor_trajectory_ids: ancestors } = trajectory;
      if ((toNumber(trajectory.trajectory_depth) ?? 0) !== 0) {
        const message = "A trajectory without a parent must have the trajectory_depth 0.";
        error("schema-violation", message, "trajectory_depth");
      }
      if (Array.isArray(ancestors) && ancestors.length > 0) {
        const message = "A trajectory without a parent must not have ancestors.";
        error("schema-violation", message, "ancestor_trajectory_ids");
      }
    }
    if (isDelta && (parentId === undefined || !this.#trajectories.has(parentId))) {
      const message = "With parent_steps_excluded, the parent must come earlier in the document.";
      error("missing-delta-parent", message, "parent_trajectory_id");
    }
    if (declaredCount === 0 && Object.hasOwn(trajectory, "first_step_id")) {
      const message = "A trajectory with no steps must not have a first_step_id.";
      error("step-count-mismatch", message, "first_step_id");
    }
    if (parentId !== undefined) this.#parents.set(id, { parentId, line });
    this.#trajectories.set(id, {
      line,
      sessionId,
      parentId,
      parentStepId: toNumber(trajectory.parent_step_id),
      isDelta,
      declaredCount,
      declaredFirst: toNumber(trajectory.first_step_id),
      stepCount: 0,
      firstStep: undefined,
      lastStepId: undefined,
      lastContiguousId: undefined,
      hasGap: false,
      lastStartTime: undefined,
      actionIds: new Set(),
    });
  }

  #checkStepRecord(
    record: JsonObject,
    id: string,
    sessionId: string | undefined,
    line: number,
  ): void {
    const state = this.#trajectories.get(id);
    if (state === undefined) {
      this.#error("step-before-trajectory", `The trajectory "${id}" must come before its steps.`, {
        line,
        trajectory_id: id,
        field_path: "trajectory_id",
      });
      return;
    }
    if (sessionId !== undefined && sessionId !== state.sessionId) {
      const expected = state.sessionId === undefined ? "no session" : `"${state.sessionId}"`;
      const message = `The step is in the session "${sessionId}", and its trajectory in ${expected}.`;
      this.#error("invalid-envelope-id", message, {
        line,
        trajectory_id: id,
        field_path: "session_id",
      });
    }
    state.stepCount++;
    if (!isObject(record.step)) return;
    const stepId = toNumber(record.step.step_id);
    const details = {
      line,
      trajectory_id: id,
      ...(stepId !== undefined && { step_id: stepId }),
    };
    if (stepId !== undefined && stepId >= 1) this.#checkStepId(stepId, state, details);
    this.#checkStartTime(record.step.start_time, state, details);
    this.#checkActions(record.step, state, details);
  }

  #checkStepId(stepId: number, state: TrajectoryState, details: Details & { line: number }): void {
    // The first step of a delta trajectory can have each number: finish() checks it.
    const expected =
      state.lastStepId !== undefined
        ? state.lastStepId + 1
        : (state.declaredFirst ?? (state.isDelta ? stepId : 1));
    if (stepId !== expected) {
      state.hasGap = true;
      this.#error("non-contiguous-step-id", `Expected the step_id ${expected}, got ${stepId}.`, {
        ...details,
        field_path: "step.step_id",
      });
    }
    state.firstStep ??= { id: stepId, line: details.line };
    state.lastStepId = stepId;
    if (!state.hasGap) state.lastContiguousId = stepId;
  }

  #checkStartTime(startTime: unknown, state: TrajectoryState, details: Details): void {
    if (typeof startTime !== "string" || parseTimestamp(startTime) === undefined) return;
    if (isAfter(state.lastStartTime, startTime)) {
      this.#report({
        rule_id: "chronology-inversion",
        severity: "WARNING",
        message: `The start_time "${startTime}" is before "${state.lastStartTime}", the start_time of the step before it.`,
        ...details,
        field_path: "step.start_time",
      });
    }
    state.lastStartTime = startTime;
  }

  #checkActions(step: JsonObject, state: TrajectoryState, details: Details): void {
    const inStep = new Set<string>();
    for (const [index, actionId] of findActionIds(step.actions)) {
      if (state.actionIds.has(actionId)) {
        this.#error("duplicate-action-id", `The action "${actionId}" is there two times.`, {
          ...details,
          action_id: actionId,
          field_path: `step.actions[${index}].action_id`,
        });
      }
      state.actionIds.add(actionId);
      inStep.add(actionId);
    }
    for (const [index, actionId] of findActionIds(step.content)) {
      if (inStep.has(actionId)) continue;
      this.#error("unresolved-action-ref", `The step has no action "${actionId}".`, {
        ...details,
        action_id: actionId,
        field_path: `step.content[${index}].action_id`,
      });
    }
  }

  /** A delta trajectory starts after steps that its chain of parents must have. */
  #checkInheritedSteps(inCycle: Set<string>): void {
    const lastSteps = new Map<string, number>();
    for (const [id, state] of this.#trajectories) {
      const parentId = inCycle.has(id) ? undefined : this.#findDeltaParent(state, inCycle);
      if (parentId === undefined) continue;
      const needed = countInherited(state);
      const available = this.#findLastStep(parentId, inCycle, lastSteps);
      if (needed <= available) continue;
      const stepId = state.firstStep?.id ?? state.declaredFirst;
      const message = `The trajectory needs the steps 1 to ${needed} of "${parentId}", which has the steps 1 to ${available}.`;
      this.#error("non-contiguous-step-id", message, {
        line: state.firstStep?.line ?? state.line,
        trajectory_id: id,
        ...(stepId !== undefined && { step_id: stepId }),
        field_path: state.firstStep ? "step.step_id" : "trajectory.first_step_id",
      });
    }
  }

  /** Finds the last step N for which a trajectory and its parents have all steps from 1 to N. */
  #findLastStep(start: string, inCycle: Set<string>, known: Map<string, number>): number {
    // A chain can be long, so do not use recursion.
    const chain: { id: string; state: TrajectoryState; parentId: string | undefined }[] = [];
    let next: string | undefined = start;
    while (next !== undefined && !known.has(next)) {
      const state = this.#trajectories.get(next) as TrajectoryState;
      const parentId = this.#findDeltaParent(state, inCycle);
      chain.push({ id: next, state, parentId });
      next = parentId;
    }
    for (const { id, state, parentId } of chain.reverse()) {
      let last = 0;
      if (parentId !== undefined) {
        const needed = countInherited(state);
        const available = known.get(parentId) as number;
        last = needed <= available ? (state.lastContiguousId ?? needed) : available;
      } else if (!state.isDelta && state.firstStep?.id === 1) {
        last = state.lastContiguousId ?? 0;
      }
      known.set(id, last);
    }
    return known.get(start) as number;
  }

  #findDeltaParent({ isDelta, parentId }: TrajectoryState, inCycle: Set<string>) {
    if (!isDelta || parentId === undefined || inCycle.has(parentId)) return undefined;
    return this.#trajectories.has(parentId) ? parentId : undefined;
  }

  #error(rule_id: string, message: string, details: Details): void {
    this.#report({ rule_id, severity: "ERROR", message, ...details });
  }
}

/** The number of steps before the first step of a delta trajectory. */
function countInherited({ firstStep, declaredFirst, parentStepId }: TrajectoryState): number {
  const first = firstStep?.id ?? declaredFirst;
  return first !== undefined ? first - 1 : (parentStepId ?? 0);
}

/** These fields are int32. The record rules report a larger number. */
function toNumber(value: unknown): number | undefined {
  const integer = getInteger(value);
  return integer === undefined ? undefined : Number(integer);
}

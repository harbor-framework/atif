import { isObject, type JsonObject } from "../json.ts";
import { findActionIds, getId } from "./values.ts";

/** A content part that names an action. */
export interface ActionReference {
  actionId: string;
  /** The place of the content part in event.step.content. */
  index: number;
  line: number;
  step: number;
}

export interface DuplicateAction {
  actionId: string;
  /** The place of the action in event.step.actions. */
  index: number;
}

/** The step that can still get content. The objects do not change, so that snapshots can share them. */
interface OpenStep {
  readonly step: number;
  readonly isAgent: boolean;
  readonly hasStopReason: boolean;
  /** An action of the step has a result, so the turn of the model is over. */
  readonly isObserved: boolean;
}

/** The state after an event, and what the event added to the state of its parent. */
interface Snapshot {
  readonly parentId: string | undefined;
  readonly openStep: OpenStep | undefined;
  readonly lastAgentStep: number | undefined;
  readonly actions: readonly string[];
  readonly step: number | undefined;
  readonly responseId: string | undefined;
  readonly references: readonly ActionReference[];
}

const LATE_STEP_KEYS = new Set(["source", "metrics", "stop_reason", "step_id", "event_ids"]);
const LATE_STEP_EMPTY_KEYS = new Set(["content", "actions", "citations"]);

/**
 * Finds the step of each event of one trajectory, as phases 1 and 2 of the stream consolidation in
 * SPEC.md do. The names R2 to R10 in the comments are the rules of phase 2.
 *
 * The state is a pure function of the events: it reports nothing, and it does not know the rules of
 * the validator. Give it each event_id only once.
 */
export class StepState {
  // The state on the active branch.
  #headId: string | undefined;
  #openStep: OpenStep | undefined;
  #lastAgentStep: number | undefined;
  #actionSteps = new Map<string, number>();
  #responseSteps = new Map<string, number>();
  #references: ActionReference[] = [];

  // The state on all branches.
  #stepCount = 0;
  readonly #snapshots = new Map<string, Snapshot>();
  /** The last event of each branch that is not active. */
  readonly #displacedTips: string[] = [];
  /** The event and the step that declared an action last. */
  readonly #declarations = new Map<string, { eventId: string; step: number }>();
  readonly #allActions = new Set<string>();
  readonly #unresolved = new Map<string, ActionReference>();

  /** True when a branch can start after the event. */
  has(eventId: string): boolean {
    return this.#snapshots.has(eventId);
  }

  /** Applies an event. Returns the actions that another step has already declared. */
  apply(event: JsonObject, line: number): DuplicateAction[] {
    const has = (key: string) => Object.hasOwn(event, key);
    const isPatch = has("trajectory") || has("session");
    // A patch of the trajectory or the session is not on a branch.
    if (isPatch && !has("step") && !has("action")) return [];
    if (has("branch") && !has("action") && !isPatch) this.#startBranch(event.branch);

    const responseId = getId(event.response_id);
    const parentId = this.#headId;
    const added = { actions: [] as string[], references: [] as ActionReference[] };
    const duplicates: DuplicateAction[] = [];
    let step: number | undefined;

    if (isObject(event.step)) {
      step = this.#findStep(event.step, responseId);
      if (step !== undefined) {
        duplicates.push(...this.#addActions(event.step.actions, step, added.actions));
        for (const [index, actionId] of findActionIds(event.step.content)) {
          if (this.#actionSteps.get(actionId) === step) continue;
          added.references.push({ actionId, index, line, step });
        }
        this.#references.push(...added.references);
      }
    }
    const actionId = isObject(event.action) ? getId(event.action.action_id) : undefined;
    const eventId = getId(event.event_id);
    if (actionId !== undefined) {
      const owner = this.#actionSteps.get(actionId);
      if (owner !== undefined) {
        // R2: a result for an action of the active branch.
        if (owner === this.#openStep?.step) this.#updateOpenStep({ isObserved: true });
      } else if (this.#allActions.has(actionId)) {
        if (eventId !== undefined) this.#updateDisplacedBranch(actionId, eventId);
        return duplicates;
      } else {
        step = this.#joinStep(responseId, true);
        this.#declare(actionId, step, added.actions);
      }
    }
    if (eventId === undefined || this.#snapshots.has(eventId)) return duplicates;

    this.#snapshots.set(eventId, {
      parentId,
      openStep: this.#openStep,
      lastAgentStep: this.#lastAgentStep,
      ...added,
      step,
      responseId:
        responseId !== undefined && this.#responseSteps.get(responseId) === step
          ? responseId
          : undefined,
    });
    if (step !== undefined) {
      for (const id of added.actions) this.#declarations.set(id, { eventId, step });
    }
    this.#headId = eventId;
    return duplicates;
  }

  /** Returns the references to an action that never arrived in the same step, on all branches. */
  findUnresolved(): ActionReference[] {
    this.#collectUnresolved();
    return [...this.#unresolved.values()];
  }

  /** Finds the step that a step event belongs to. Undefined: the event changes no step. */
  #findStep(event: JsonObject, responseId: string | undefined): number | undefined {
    const { source } = event;
    if (source === "user" || source === "system") {
      // R3 and R4: the event is a complete step.
      this.#openStep = undefined;
      return ++this.#stepCount;
    }
    let step = responseId === undefined ? undefined : this.#responseSteps.get(responseId);
    if (step === undefined && isLateStep(event)) {
      // R9: late metrics belong to the last step of the agent.
      step = this.#lastAgentStep;
      if (step === undefined) return undefined;
    } else {
      // R5 has the step already. R6, R7, R8 and R10 are in joinStep.
      step ??= this.#joinStep(responseId, typeof source !== "string" || source === "agent");
    }
    if (responseId !== undefined) this.#responseSteps.set(responseId, step);
    if (step === this.#openStep?.step && typeof event.stop_reason === "string") {
      this.#updateOpenStep({ hasStopReason: true });
    }
    return step;
  }

  /** Returns the step of the response, or the open step (R7), or a new step (R6, R8 and R10). */
  #joinStep(responseId: string | undefined, isAgent: boolean): number {
    const known = responseId === undefined ? undefined : this.#responseSteps.get(responseId);
    if (known !== undefined) return known;
    const open = this.#openStep;
    if (responseId === undefined && open?.isAgent && !open.isObserved && !open.hasStopReason) {
      return open.step;
    }
    const step = ++this.#stepCount;
    this.#openStep = { step, isAgent, hasStopReason: false, isObserved: false };
    if (isAgent) this.#lastAgentStep = step;
    if (responseId !== undefined) this.#responseSteps.set(responseId, step);
    return step;
  }

  #addActions(actions: unknown, step: number, added: string[]): DuplicateAction[] {
    const duplicates: DuplicateAction[] = [];
    const inEvent = new Set<string>();
    for (const [index, actionId] of findActionIds(actions)) {
      const owner = this.#actionSteps.get(actionId);
      if (inEvent.has(actionId) || (owner !== undefined && owner !== step)) {
        duplicates.push({ actionId, index });
      } else if (owner === undefined) {
        this.#declare(actionId, step, added);
      }
      inEvent.add(actionId);
      this.#allActions.add(actionId);
    }
    return duplicates;
  }

  #declare(actionId: string, step: number, added: string[]): void {
    this.#actionSteps.set(actionId, step);
    this.#allActions.add(actionId);
    added.push(actionId);
  }

  #updateOpenStep(change: Partial<OpenStep>): void {
    if (this.#openStep !== undefined) this.#openStep = { ...this.#openStep, ...change };
  }

  /** Goes back to the state after an earlier event, or to the empty state. */
  #startBranch(branch: unknown): void {
    const hasTarget = isObject(branch) && Object.hasOwn(branch, "after_event_id");
    const targetId = hasTarget ? getId(branch.after_event_id) : undefined;
    // The branch is not valid. SPEC.md: go on at the active event.
    if (hasTarget && (targetId === undefined || !this.#snapshots.has(targetId))) return;

    this.#collectUnresolved();
    if (this.#headId !== undefined && this.#headId !== targetId) {
      this.#displacedTips.push(this.#headId);
    }
    this.#headId = targetId;
    this.#actionSteps = new Map();
    this.#responseSteps = new Map();
    this.#references = [];

    const target = targetId === undefined ? undefined : this.#snapshots.get(targetId);
    this.#openStep = target?.openStep;
    this.#lastAgentStep = target?.lastAgentStep;
    for (const snapshot of [...this.#walkBack(targetId)].reverse()) {
      const { step, actions, responseId, references } = snapshot[1];
      if (step !== undefined) {
        for (const actionId of actions) this.#actionSteps.set(actionId, step);
        if (responseId !== undefined) this.#responseSteps.set(responseId, step);
      }
      this.#references.push(...references);
    }
  }

  /** A late result for an action of an old branch: only the tip of that branch moves. */
  #updateDisplacedBranch(actionId: string, eventId: string): void {
    const declaration = this.#declarations.get(actionId);
    if (declaration === undefined || this.#snapshots.has(eventId)) return;
    const tipIndex = this.#findDisplacedTip(declaration.eventId);
    if (tipIndex === -1) return;
    const parentId = this.#displacedTips[tipIndex] as string;
    const tip = this.#snapshots.get(parentId) as Snapshot;
    const openStep =
      tip.openStep?.step === declaration.step
        ? { ...tip.openStep, isObserved: true }
        : tip.openStep;
    this.#snapshots.set(eventId, {
      parentId,
      openStep,
      lastAgentStep: tip.lastAgentStep,
      actions: [],
      references: [],
      step: undefined,
      responseId: undefined,
    });
    this.#displacedTips[tipIndex] = eventId;
  }

  /** Finds the oldest branch with the event. The events of the active branch do not count. */
  #findDisplacedTip(eventId: string): number {
    const visited = new Set<string>();
    for (const [id] of this.#walkBack(this.#headId)) visited.add(id);
    return this.#displacedTips.findIndex((tipId) => {
      for (const [id] of this.#walkBack(tipId)) {
        if (visited.has(id)) return false;
        if (id === eventId) return true;
        visited.add(id);
      }
      return false;
    });
  }

  *#walkBack(eventId: string | undefined): Iterable<[string, Snapshot]> {
    let id = eventId;
    while (id !== undefined) {
      const snapshot = this.#snapshots.get(id) as Snapshot;
      yield [id, snapshot];
      id = snapshot.parentId;
    }
  }

  #collectUnresolved(): void {
    for (const reference of this.#references) {
      const { actionId, step, line, index } = reference;
      if (this.#actionSteps.get(actionId) !== step) {
        this.#unresolved.set(`${line}:${index}`, reference);
      }
    }
  }
}

/** R9: the event has only metrics or a stop reason. */
function isLateStep(event: JsonObject): boolean {
  if (event.source !== "agent") return false;
  if ((event.metrics ?? null) === null && (event.stop_reason ?? null) === null) return false;
  return Object.entries(event).every(
    ([key, value]) =>
      LATE_STEP_KEYS.has(key) ||
      (LATE_STEP_EMPTY_KEYS.has(key) && Array.isArray(value) && value.length === 0),
  );
}

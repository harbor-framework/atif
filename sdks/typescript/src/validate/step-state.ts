import { isObject, type JsonObject } from "../json.ts";
import { PersistentMap } from "./persistent-map.ts";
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

/** The references to one action from one step. */
interface ReferenceList {
  readonly reference: ActionReference;
  readonly previous: ReferenceList | undefined;
}

/** What the events of one branch declared. The keys are the numbers from `#getKey`. */
interface BranchState {
  readonly actionSteps: PersistentMap<number>;
  readonly responseSteps: PersistentMap<number>;
  /** The references to an action that the same step has not declared, by step and action. */
  readonly openReferences: PersistentMap<ReferenceList>;
}

/** The state after an event. */
interface Snapshot {
  readonly parentId: string | undefined;
  readonly openStep: OpenStep | undefined;
  readonly lastAgentStep: number | undefined;
  readonly branch: BranchState;
}

/** What an event adds to the state of its branch. */
interface Additions {
  step: number;
  actions?: string[];
  references?: ActionReference[];
  responseId?: string | undefined;
}

const EMPTY_BRANCH: BranchState = {
  actionSteps: new PersistentMap(),
  responseSteps: new PersistentMap(),
  openReferences: new PersistentMap(),
};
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
  #branch = EMPTY_BRANCH;

  // The state on all branches.
  #stepCount = 0;
  readonly #snapshots = new Map<string, Snapshot>();
  readonly #keys = new Map<string, number>();
  /** The last event of each branch that is not active. */
  readonly #displacedTips: string[] = [];
  /** The index of the first displaced tip that has the event in its history. */
  readonly #tipOfEvent = new Map<string, number>();
  /** The event and the step that declared an action last. */
  readonly #declarations = new Map<string, { eventId: string; step: number }>();
  readonly #allActions = new Set<string>();
  readonly #unresolved = new Set<ActionReference>();
  /** The parts of the open references that `#unresolved` already has. */
  readonly #collected = new WeakSet<object>();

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
    const actions: string[] = [];
    const references: ActionReference[] = [];
    let duplicates: DuplicateAction[] = [];
    let step: number | undefined;

    if (isObject(event.step)) {
      step = this.#findStep(event.step, responseId);
      if (step !== undefined) {
        duplicates = this.#addActions(event.step.actions, step, actions);
        for (const [index, actionId] of findActionIds(event.step.content)) {
          if (this.#getActionStep(actionId) === step) continue;
          references.push({ actionId, index, line, step });
        }
        this.#extendActive({ step, references });
      }
    }
    const actionId = isObject(event.action) ? getId(event.action.action_id) : undefined;
    const eventId = getId(event.event_id);
    if (actionId !== undefined) {
      const owner = this.#getActionStep(actionId);
      if (owner !== undefined) {
        // R2: a result for an action of the active branch.
        if (owner === this.#openStep?.step) this.#updateOpenStep({ isObserved: true });
      } else if (this.#allActions.has(actionId)) {
        if (eventId !== undefined) this.#updateDisplacedBranch(actionId, eventId);
        return duplicates;
      } else {
        step = this.#joinStep(responseId, true);
        this.#declare(actionId, step, actions);
      }
    }
    if (eventId === undefined || this.#snapshots.has(eventId)) return duplicates;

    // An event without an event_id is not in the history, so start from the state of the parent.
    let branch = this.#getSnapshot(parentId)?.branch ?? EMPTY_BRANCH;
    if (step !== undefined) {
      const isOwner = responseId !== undefined && this.#getResponseStep(responseId) === step;
      const additions = { step, actions, references, responseId: isOwner ? responseId : undefined };
      branch = this.#extend(branch, additions);
      for (const id of actions) this.#declarations.set(id, { eventId, step });
    }
    this.#snapshots.set(eventId, {
      parentId,
      openStep: this.#openStep,
      lastAgentStep: this.#lastAgentStep,
      branch,
    });
    this.#headId = eventId;
    return duplicates;
  }

  /** Returns the references to an action that never arrived in the same step, on all branches. */
  findUnresolved(): ActionReference[] {
    this.#collectUnresolved();
    return [...this.#unresolved];
  }

  /** Finds the step that a step event belongs to. Undefined: the event changes no step. */
  #findStep(event: JsonObject, responseId: string | undefined): number | undefined {
    const { source } = event;
    if (source === "user" || source === "system") {
      // R3 and R4: the event is a complete step.
      this.#openStep = undefined;
      return ++this.#stepCount;
    }
    let step = responseId === undefined ? undefined : this.#getResponseStep(responseId);
    if (step === undefined && isLateStep(event)) {
      // R9: late metrics belong to the last step of the agent.
      step = this.#lastAgentStep;
      if (step === undefined) return undefined;
    } else {
      // R5 has the step already. R6, R7, R8 and R10 are in joinStep.
      step ??= this.#joinStep(responseId, typeof source !== "string" || source === "agent");
    }
    if (responseId !== undefined) this.#extendActive({ step, responseId });
    if (step === this.#openStep?.step && typeof event.stop_reason === "string") {
      this.#updateOpenStep({ hasStopReason: true });
    }
    return step;
  }

  /** Returns the step of the response, or the open step (R7), or a new step (R6, R8 and R10). */
  #joinStep(responseId: string | undefined, isAgent: boolean): number {
    const known = responseId === undefined ? undefined : this.#getResponseStep(responseId);
    if (known !== undefined) return known;
    const open = this.#openStep;
    if (responseId === undefined && open?.isAgent && !open.isObserved && !open.hasStopReason) {
      return open.step;
    }
    const step = ++this.#stepCount;
    this.#openStep = { step, isAgent, hasStopReason: false, isObserved: false };
    if (isAgent) this.#lastAgentStep = step;
    if (responseId !== undefined) this.#extendActive({ step, responseId });
    return step;
  }

  #addActions(actions: unknown, step: number, added: string[]): DuplicateAction[] {
    const duplicates: DuplicateAction[] = [];
    const inEvent = new Set<string>();
    for (const [index, actionId] of findActionIds(actions)) {
      const owner = this.#getActionStep(actionId);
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
    this.#extendActive({ step, actions: [actionId] });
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
    if (this.#headId !== undefined && this.#headId !== targetId) this.#displaceTip(this.#headId);
    const target = this.#getSnapshot(targetId);
    this.#headId = targetId;
    this.#openStep = target?.openStep;
    this.#lastAgentStep = target?.lastAgentStep;
    this.#branch = target?.branch ?? EMPTY_BRANCH;
  }

  #displaceTip(tipId: string): void {
    const tipIndex = this.#displacedTips.push(tipId) - 1;
    // When an event has a tip, all events before it have one too.
    let id: string | undefined = tipId;
    while (id !== undefined && !this.#tipOfEvent.has(id)) {
      this.#tipOfEvent.set(id, tipIndex);
      id = this.#getSnapshot(id)?.parentId;
    }
  }

  /** A late result for an action of an old branch: only the tip of that branch moves. */
  #updateDisplacedBranch(actionId: string, eventId: string): void {
    const declaration = this.#declarations.get(actionId);
    if (declaration === undefined || this.#snapshots.has(eventId)) return;
    // The active branch does not have the action, so it does not have this event.
    const tipIndex = this.#tipOfEvent.get(declaration.eventId);
    if (tipIndex === undefined) return;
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
      branch: tip.branch,
    });
    this.#displacedTips[tipIndex] = eventId;
    this.#tipOfEvent.set(eventId, tipIndex);
  }

  #collectUnresolved(): void {
    this.#branch.openReferences.visitNew(this.#collected, (references) => {
      let list: ReferenceList | undefined = references;
      for (; list !== undefined && !this.#collected.has(list); list = list.previous) {
        this.#collected.add(list);
        this.#unresolved.add(list.reference);
      }
    });
  }

  #extendActive(additions: Additions): void {
    this.#branch = this.#extend(this.#branch, additions);
  }

  #extend(branch: BranchState, additions: Additions): BranchState {
    const { step, actions = [], references = [], responseId } = additions;
    let { actionSteps, responseSteps, openReferences } = branch;
    for (const actionId of actions) {
      actionSteps = actionSteps.set(this.#getKey(actionId), step);
      openReferences = openReferences.set(this.#getKey(`${step} ${actionId}`), undefined);
    }
    for (const reference of references) {
      const key = this.#getKey(`${step} ${reference.actionId}`);
      openReferences = openReferences.set(key, { reference, previous: openReferences.get(key) });
    }
    if (responseId !== undefined) responseSteps = responseSteps.set(this.#getKey(responseId), step);
    return { actionSteps, responseSteps, openReferences };
  }

  #getActionStep(actionId: string): number | undefined {
    return this.#branch.actionSteps.get(this.#getKey(actionId));
  }

  #getResponseStep(responseId: string): number | undefined {
    return this.#branch.responseSteps.get(this.#getKey(responseId));
  }

  #getSnapshot(eventId: string | undefined): Snapshot | undefined {
    return eventId === undefined ? undefined : this.#snapshots.get(eventId);
  }

  /** Returns the number of a text, for the persistent maps. */
  #getKey(text: string): number {
    let key = this.#keys.get(text);
    if (key === undefined) {
      key = this.#keys.size;
      this.#keys.set(text, key);
    }
    return key;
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

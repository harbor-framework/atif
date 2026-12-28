import { isObject, type JsonObject } from "../json.ts";
import { PersistentMap } from "./persistent-map.ts";
import { findActionIds, getId } from "./values.ts";

/** A content part that names an action. */
interface ActionReference {
  actionId: string;
  /** The place of the content part in event.step.content. */
  index: number;
  line: number;
  /** The reference before it, from the same step to the same action. */
  previous: ActionReference | undefined;
}

interface DuplicateAction {
  actionId: string;
  /** The place of the action in event.step.actions. */
  index: number;
}

/** What the next event depends on. It never changes. The keys of the maps are from `#getKey`. */
interface State {
  /** The step that takes the next event of the agent. Undefined when the turn is over. */
  readonly openStep: number | undefined;
  readonly lastAgentStep: number | undefined;
  /** The step of each action. */
  readonly actions: PersistentMap<number>;
  /** The step of each response. */
  readonly responses: PersistentMap<number>;
  /** The last reference to an action that the same step has not declared, by step and action. */
  readonly openReferences: PersistentMap<ActionReference>;
}

/** An event of the history, with the state after it. */
interface HistoryEvent {
  readonly parent: HistoryEvent | undefined;
  state: State;
  /** Set when a branch jumps away from the event. All events of the old branch share the object. */
  oldBranch?: { tip: HistoryEvent };
}

const EMPTY_STATE: State = {
  openStep: undefined,
  lastAgentStep: undefined,
  actions: new PersistentMap(),
  responses: new PersistentMap(),
  openReferences: new PersistentMap(),
};
const LATE_STEP_KEYS = new Set(["source", "metrics", "stop_reason", "step_id", "event_ids"]);
const LATE_STEP_EMPTY_KEYS = new Set(["content", "actions", "citations"]);

/**
 * Finds the step of each event of one trajectory, as phases 1 and 2 of the stream consolidation in
 * SPEC.md do. The names R2 to R10 in the comments are the rules of phase 2. One part of R4 is missing:
 * a compaction boundary and its summary stay two steps.
 *
 * The state is a pure function of the events: it reports nothing, and it does not know the rules of
 * the validator. Give it each event_id only once.
 */
export class StepState {
  /** The start, before all events. */
  readonly #root: HistoryEvent = { parent: undefined, state: EMPTY_STATE };
  /** The last event of the active branch. */
  #head = this.#root;
  readonly #oldBranches: { tip: HistoryEvent }[] = [];
  readonly #events = new Map<string, HistoryEvent>();
  /** The event and the step that declared an action last, on all branches. */
  readonly #declarations = new Map<string, { event: HistoryEvent; step: number }>();
  readonly #keys = new Map<string, number>();
  #stepCount = 0;

  /** True when a branch can start after the event. */
  has(eventId: string): boolean {
    return this.#events.has(eventId);
  }

  /** Applies an event. Returns the actions that another step has already declared. */
  apply(event: JsonObject, line: number): DuplicateAction[] {
    const has = (key: string) => Object.hasOwn(event, key);
    const isPatch = has("trajectory") || has("session");
    // A patch of the trajectory or the session is not on a branch.
    if (isPatch && !has("step") && !has("action")) return [];
    if (has("branch") && !has("action") && !isPatch) this.#startBranch(event.branch);

    const responseId = getId(event.response_id);
    const actionId = isObject(event.action) ? getId(event.action.action_id) : undefined;
    let duplicates: DuplicateAction[] = [];
    let current = actionId === undefined ? undefined : this.#addLateResult(actionId);
    if (current === undefined && (has("step") || has("action"))) {
      this.#head = { parent: this.#head, state: this.#head.state };
      if (isObject(event.step)) duplicates = this.#applyStep(event.step, responseId, line);
      if (actionId !== undefined) this.#applyAction(actionId, responseId);
    }
    // An event with only a branch is another name for the event that it goes back to.
    current ??= this.#head;
    const eventId = getId(event.event_id);
    if (eventId !== undefined) this.#events.set(eventId, current);
    return duplicates;
  }

  /**
   * Returns the references to an action that the same step does not have at the end of a branch. The
   * branches are the ones of phase 1, steps 2 and 3: a later event can go on with an old branch.
   */
  findUnresolved(): ActionReference[] {
    const unresolved = new Set<ActionReference>();
    const seen = new WeakSet<object>();
    const visited = new Set<HistoryEvent>();
    for (const { tip } of [{ tip: this.#head }, ...this.#oldBranches]) {
      if (visited.has(tip)) continue;
      for (let at: HistoryEvent | undefined = tip; at && !visited.has(at); at = at.parent) {
        visited.add(at);
      }
      tip.state.openReferences.visitNew(seen, (last) => {
        let reference: ActionReference | undefined = last;
        for (; reference && !unresolved.has(reference); reference = reference.previous) {
          unresolved.add(reference);
        }
      });
    }
    return [...unresolved];
  }

  #applyStep(content: JsonObject, responseId: string | undefined, line: number): DuplicateAction[] {
    const step = this.#findStep(content, responseId);
    if (step === undefined) return [];
    const duplicates: DuplicateAction[] = [];
    const inEvent = new Set<string>();
    for (const [index, actionId] of findActionIds(content.actions)) {
      const owner = this.#getActionStep(actionId);
      if (inEvent.has(actionId) || (owner !== undefined && owner !== step)) {
        duplicates.push({ actionId, index });
      } else if (owner === undefined) {
        this.#declare(actionId, step);
      }
      inEvent.add(actionId);
    }
    for (const [index, actionId] of findActionIds(content.content)) {
      if (this.#getActionStep(actionId) === step) continue;
      const { openReferences } = this.#head.state;
      const key = this.#getKey(`${step} ${actionId}`);
      const reference = { actionId, index, line, previous: openReferences.get(key) };
      this.#update({ openReferences: openReferences.set(key, reference) });
    }
    return duplicates;
  }

  #applyAction(actionId: string, responseId: string | undefined): void {
    const owner = this.#getActionStep(actionId);
    if (owner === undefined) {
      this.#declare(actionId, this.#findStep({}, responseId) as number);
    } else if (owner === this.#head.state.openStep) {
      // R2: after the first result of an action, the turn of the model is over.
      this.#update({ openStep: undefined });
    }
  }

  /** A result for an action of an old branch goes to the end of that branch only. */
  #addLateResult(actionId: string): HistoryEvent | undefined {
    const declaration = this.#declarations.get(actionId);
    const oldBranch = declaration?.event.oldBranch;
    if (oldBranch === undefined || this.#getActionStep(actionId) !== undefined) return undefined;
    const { tip } = oldBranch;
    const openStep = tip.state.openStep === declaration?.step ? undefined : tip.state.openStep;
    oldBranch.tip = { parent: tip, state: { ...tip.state, openStep }, oldBranch };
    return oldBranch.tip;
  }

  /** Finds the step of a step event or of a new action. Undefined: the event changes no step. */
  #findStep(content: JsonObject, responseId: string | undefined): number | undefined {
    const { source } = content;
    const { openStep, lastAgentStep, responses } = this.#head.state;
    const response = responseId === undefined ? undefined : this.#getKey(responseId);
    const responseStep = response === undefined ? undefined : responses.get(response);
    let step: number | undefined;
    if (source !== "user" && source !== "system") {
      // R5: the step of the same response.
      step = responseStep;
      if (step === undefined && isLateStep(content)) {
        // R9: late metrics belong to the last step of the agent.
        step = lastAgentStep;
        if (step === undefined) return undefined;
      }
      // R7: the open step.
      if (response === undefined) step ??= openStep;
    }
    if (step === undefined) {
      // R3, R4, R6, R8 and R10: a new step.
      step = ++this.#stepCount;
      const isAgent = typeof source !== "string" || source === "agent";
      this.#update(isAgent ? { openStep: step, lastAgentStep: step } : { openStep: undefined });
    }
    if (response !== undefined && responseStep === undefined) {
      this.#update({ responses: responses.set(response, step) });
    }
    if (typeof content.stop_reason === "string" && step === this.#head.state.openStep) {
      this.#update({ openStep: undefined });
    }
    return step;
  }

  #declare(actionId: string, step: number): void {
    const { actions, openReferences } = this.#head.state;
    this.#update({
      actions: actions.set(this.#getKey(actionId), step),
      openReferences: openReferences.set(this.#getKey(`${step} ${actionId}`), undefined),
    });
    this.#declarations.set(actionId, { event: this.#head, step });
  }

  /** Goes back to an earlier event, or to the start. */
  #startBranch(branch: unknown): void {
    const hasTarget = isObject(branch) && Object.hasOwn(branch, "after_event_id");
    const target = hasTarget ? this.#events.get(branch.after_event_id as string) : this.#root;
    // For an unknown event, SPEC.md says: go on after the last event.
    if (target === undefined || target === this.#head) return;
    const oldBranch = { tip: this.#head };
    this.#oldBranches.push(oldBranch);
    // When an event is on an old branch, all events before it are on one too.
    for (let at: HistoryEvent | undefined = this.#head; at && !at.oldBranch; at = at.parent) {
      at.oldBranch = oldBranch;
    }
    this.#head = target;
  }

  #update(change: Partial<State>): void {
    this.#head.state = { ...this.#head.state, ...change };
  }

  #getActionStep(actionId: string): number | undefined {
    return this.#head.state.actions.get(this.#getKey(actionId));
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

# ATIF Conformance Test Suite

This directory contains the language-agnostic conformance test suite for the **Agent Trajectory Interchange Format (ATIF)**. Test cases are discovered directly from the filesystem using a **folder-per-case** layout (`<suite>/<case>/`) — there is no central manifest file. Any SDK, validator, harness exporter, or stream consolidator implementing ATIF v1.x or ATIF v2.0 can traverse `conformance/` to verify spec compliance.

## Structure

- **`rules.json`**: Canonical machine-readable registry of kebab-case rule slugs (47 total: 35 validation rules, 6 reader recovery rules, and 6 consolidation diagnostic rules). Top-level JSON object with exact keys:
  - `schema_version`: Strictly `"1.0"`.
  - `rules`: JSON object mapping each rule slug matching `^[a-z][a-z0-9]*(-[a-z0-9]+)*$` to an object with exact keys:
    - `category`: One of `"framing"`, `"identity"`, `"ordering"`, `"semantics"`, `"v1"`, `"reader"`, `"consolidation"`, or `"migration"`.
    - `severities`: Non-empty array of unique strings from `"ERROR"`, `"WARNING"`, and `"INFO"`.
    - `summary`: Non-empty string describing the rule condition.
- **Folder-per-case layout (`<suite>/<case>/`)**:
  - Case directory names match `^[a-z0-9][a-z0-9._-]*$` and are sorted deterministically in ASCII order.
  - Canonical case IDs are the directory path relative to `conformance/` (for example, `v1/valid/minimal-v1.0`, `v2/consolidation/basic-session`, `v2/hydration/basic-structural-and-metrics`, or `v2/reader/truncated-final-line`).
  - Required fixture files per case directory:
    - `input.<ext>` — `input.json` for `v1/{valid,invalid}/`, `input.atif-e.jsonl` for `v2/events/{valid,invalid}/` and `v2/consolidation/`, and `input.atif.jsonl` for `v2/trajectories/{valid,invalid}/` and `v2/hydration/`.
    - `expected.atif.jsonl` — golden consolidated output for `v2/consolidation/<case>/` and golden hydrated output for `v2/hydration/<case>/`.
    - Matching `input.atif-e.jsonl` + `expected.atif-e.jsonl` **or** `input.atif.jsonl` + `expected.atif.jsonl` — golden lenient-reader input and re-emitted output pair for `v2/reader/<case>/`.
  - Optional metadata files per case directory (note: `case.json` with non-empty `rules` is required on invalid validation cases):
    - `case.json` — JSON object with allowed keys:
      - `description`: Optional non-empty string summarizing the invariant exercised.
      - `rules`: Optional array of unique rule slugs registered in `rules.json` (required and non-empty on invalid validation cases; disallowed on `v2/hydration/<case>/` since hydration emits no rule diagnostics). Allowed categories per suite:
        - `v1/*`: `category: "v1"` or slug in `{"invalid-document-framing", "invalid-json"}`.
        - `v2/events/*` and `v2/trajectories/*`: `category` in `{"framing", "identity", "ordering", "semantics"}`.
        - `v2/reader/*`: `category: "reader"`.
        - `v2/consolidation/*`: `category: "consolidation"`.
        - Validation runners check **subset** semantics (`set(rules) <= {f.rule_id for f in findings}`) rather than exact ordered equality so cascading or secondary findings do not create brittle cross-SDK mismatches.
      - `allow_invalid_input`: Optional boolean allowed **only** on `v2/consolidation/<case>/` (rejected on all other suites; defaults to `false`). Indicates that `input.atif-e.jsonl` intentionally violates strict `events` validation (for example, `branch` paired with `action`, an unknown `after_event_id`, or a malformed event payload) to test diagnostic recovery. `scripts/validate-spec.mjs` still enforces valid RFC 8259 NDJSON object syntax on every line **and** asserts that strict `validateV2Document()` actually rejects the input (zero silent relaxation).
      - `allow_invalid_output`: Optional boolean allowed **only** on `v2/consolidation/<case>/` (rejected on all other suites; defaults to `false`). Indicates that `expected.atif.jsonl` intentionally omits a required consolidated field (for example, `agent.name` or `action.name` never supplied by valid input events) because consolidators emit faithfully without fabricating names. `scripts/validate-spec.mjs` still enforces valid NDJSON object syntax on every line **and** asserts that strict `validateV2Document()` actually rejects the expected output.
      - `self_contained`: Optional boolean allowed **only** on `v2/consolidation/<case>/` (rejected on all other suites; defaults to `false`). Selects Self-Contained Mode (`self_contained=true`, retaining stamped copied prefix steps with `parent_steps_excluded: false`) instead of Delta Mode (`false`).
      - `recompute`: Optional boolean allowed **only** on `v2/hydration/<case>/` (rejected on all other suites; defaults to `false`). Controls both `Trajectory.{status, start_time, end_time, final_metrics}` and `Session.{start_time, end_time, final_metrics}`. When `false`, existing values are preserved while structural fields are recomputed; when `true`, those summary/rollup fields are overwritten from serialized steps/actions (native steps only for `Session`), still preserving existing explicit `start_time`, `end_time`, and `final_metrics` when no timestamps or metric-bearing steps/actions exist to derive replacements from.
      - `allow_unknown_meta_fields`: Optional boolean allowed **only** on `v2/reader/<case>/` (rejected on all other suites), indicating that `expected.*` retains an unknown forward-compatible field on line-1 `meta`.
      - Omitting `case.json` (on valid/golden cases) uses defaults (no expected rules, `allow_invalid_input: false` / `allow_invalid_output: false` / `self_contained: false` on `v2/consolidation/`, `recompute: false` on `v2/hydration/`, and `allow_unknown_meta_fields: false` on `v2/reader/`).
    - `NOTES.md` — optional human-readable background notes for complex cases.
  - Unexpected loose files, subdirectories, or symlinks anywhere under `conformance/` are rejected by `scripts/validate-spec.mjs`.
- **Duplicate JSON object keys**: Conformance fixtures and validators follow RFC 8259 / ECMA-262 **last-key-wins** semantics when duplicate keys appear in a JSON object (matching `ajv` / `JSON.parse` and Python's `json.loads`).
- **Archival ATIF v1.x ISO 8601 timestamps**: `Step.timestamp` in `v1/*` accepts date-only `YYYY-MM-DD`, `T` or space date-time separators, and colon-less timezone offsets such as `+0000`, while rejecting impossible UTC calendar dates (such as `2026-02-30`).

### Suites

- **`v1/valid/<case>/` & `v1/invalid/<case>/`** (`input.json`): ATIF v1.x trajectory vectors (22 valid, 31 invalid): v1.0 minimal trajectories; v1.6 multimodal images (`media_type` allowlist, relative/absolute/URL path forms, `ContentPart` discriminator rules, empty text parts, explicit `null` `ObservationResult.content`) and pre-v1.7 `session_id`-only `SubagentTrajectoryRef`; v1.7 `llm_call_count` bounds & deterministic `llm_call_count: 0` dispatch rules, `ToolCall.extra` & `ObservationResult.extra`, optional/run-scoped `session_id`, embedded `subagent_trajectories` (`trajectory_id` presence, uniqueness, and recursive validation), and external vs. embedded `SubagentTrajectoryRef` resolvability; v1.8 canonical audio MIME types, documented audio MIME aliases, non-negative `duration_sec`, and audio parts inside observations; plus strict unknown-field (`extra: "forbid"`) and structural negative vectors. Note: `validateV1Document()` in `scripts/validate-spec.mjs` checks keys against the union of v1.x fields while version-gating `session_id` (`<= 1.6`), `subagent_trajectory_ref` resolvability/lookup (`>= 1.7`), and `audio` `ContentPart` (`>= 1.8`).
- **`v2/events/valid/<case>/` & `v2/events/invalid/<case>/`** (`input.atif-e.jsonl`): ATIF v2.0 append-only `events` streams (12 valid, 19 invalid), exercising line-1 `meta`, `EventBranch` rollbacks, root branches, and open-step rewind action updates, out-of-order parallel tool calls, multi-environment `EnvironmentDefinition[]`, closed `Action.executor` planes, canonical actions (`file_read`/`file_write`/`file_delete` SHA-256 digests, `message_send`/`message_read`, orthogonal `mcp`), blobs/truncation, compaction, coalesced action upserts, step-scoped action markers, monotonic `event.seq`, opaque `null` payloads, warning-only duplicate `event_id`s, and `ATIF-v2.1` forward compatibility.
- **`v2/trajectories/valid/<case>/` & `v2/trajectories/invalid/<case>/`** (`input.atif.jsonl`): ATIF v2.0 consolidated `trajectories` documents (6 valid, 26 invalid), exercising `meta.manifest`, standalone single-trajectory runs, multi-trajectory lineage and root lineage invariants, Delta Mode `parent_steps_excluded` inherited prefix coverage, `Step.agent_name`, `Step.citations`, `StepMetrics.duration_ms`, `Step.compaction`, inclusive token accounting (including subset totals requiring enclosing `input_tokens`/`output_tokens`), chronology inversion warnings, and `com.harborframework.*` / RFC 3986 URI extension namespaces.
- **`v2/consolidation/<case>/`** (`input.atif-e.jsonl` → `expected.atif.jsonl`): Golden pairs (22 cases, sorted ASCII) testing the normative Three-Phase Stream Consolidation Algorithm and all 6 `consolidation-*` diagnostic rules:
  1. `bare-action-opens-step`: Standalone `{ action }` event opening Step 1 (`R6`) with synthesized `ContentPart(type="action")` and `total_llm_calls: 0`
  2. `basic-session`: Reference end-to-end session with a cancelled retry (`traj-1#retry-1`), inherited `environments`, root `ancestor_trajectory_ids: []`, and pass-through `com.example.annotation` extension record
  3. `branch-off-a-branch`: Multi-level off-trunk rewind producing grandchild Delta lineage (`traj-1` → `traj-1#rewind-1` → `traj-1#rewind-1#rewind-1`)
  4. `branch-paired-with-action`: `event.branch` paired with an `action` payload (`consolidation-branch-ignored`, `allow_invalid_input: true`) — branch ignored while keeping the action update
  5. `branching-rewind`: Explicit standalone `EventBranch` rollback (`reason: "rewind"`) producing Delta child lineage (`traj-rw#rewind-1`) with inherited `environments`
  6. `compaction-and-folding`: Consecutive `system` compaction boundary + summary-only follow-up coalescing (`R3`), header-event `step_id_start: 1` resolution, adjacent text/unsigned-reasoning folding, and non-folding guards (`truncated_fields`, `extensions`, signed/redacted reasoning)
  7. `duplicate-event-id`: Repeated `[trajectory_id, event_id]` and `[session_id, event_id]` deduplicated first-seen-wins (`consolidation-duplicate-event-id`)
  8. `invalid-event-payload`: Malformed event records (missing `trajectory_id`, missing `session_id`, and empty event payload on `ATIF-v2.0`) skipped with `consolidation-invalid-event-payload` (`allow_invalid_input: true`)
  9. `mid-step-fork`: Fork mid-step inside Step 2 retaining the fork-consistent Step 2 (`original_trajectory_id: "traj-1"`, `first_step_id: 2`) without leaking post-fork trunk updates or double-counting inference in `Session.final_metrics`
  10. `mid-step-fork-self-contained`: Self-Contained Mode (`self_contained: true`) counterpart of `mid-step-fork`, retaining copied Step 1 and fork-consistent Step 2 stamped with `original_trajectory_id` / `original_trajectory_reason` and `parent_steps_excluded: false`
  11. `missing-action-name`: Valid event stream whose action never supplies `action.name` (`consolidation-missing-action-name`, `allow_invalid_output: true`) — emitted faithfully without fabricating a name
  12. `missing-agent-name`: Valid event stream whose trajectory never supplies `agent.name` (`consolidation-missing-agent-name`, `allow_invalid_output: true`) — emitted faithfully without fabricating a name
  13. `multi-env-and-metrics`: Named `environments[]` upsert by `name`, explicit `[]` clear-patch, `Action.metrics` internal LLM call rollup, all-or-nothing `total_cost_usd` / uniform `cost_source`, and `GranularTokenUsage` left-fold summation
  14. `multi-partial-patch`: `CanonicalMultiAction` (`multi`) same-length positional `R2` partial patch merging preserving required nested variant fields
  15. `multi-retry-rewind-counter`: Two retries and one rewind on the same parent pinning per-`(parent_trajectory_id, parent_reason)` counter `k` in displacement order (`#retry-1`, `#retry-2`, `#rewind-1`)
  16. `multi-root`: Multiple independent root trajectories sharing a session emitted in first-appearance order before children
  17. `paired-example-no-metrics-response-id`: Normative `SPEC.md` intro Paired Example verifying `event.response_id` does **not** fabricate an empty `Step.metrics` object when no metrics event was emitted
  18. `parallel-tools-out-of-order`: Parallel tool calls completing out of order with zero phantom branches and verbatim `.500Z` timestamp preservation
  19. `r9-late-metrics`: Late `R9` `{ step }` (`source: "agent"`) carrying only `metrics` / `stop_reason` attached to the most recent agent step (and no-op before any agent step exists)
  20. `root-branch`: `event.branch` with omitted `after_event_id` branching from root (displaced branch has `parent_trajectory_id: "traj-1"`, omitted `parent_event_id` / `parent_step_id` / `parent_steps_excluded`, `first_step_id: 1`)
  21. `subagent-parent-action-id`: Delegated child `trajectory_id` with `parent_reason: "subagent"` and `parent_action_id` resolving `parent_step_id` via the parent's `Action.action_id` index
  22. `unknown-after-event-id-fallback`: Unrecognized `event.branch.after_event_id` falling back to linear chaining at the active tip (`consolidation-unknown-branch-target`, `allow_invalid_input: true`)
- **`v2/hydration/<case>/`** (`input.atif.jsonl` → `expected.atif.jsonl`): Standalone Phase 3 hydration golden pairs (9 cases, decoupled from stream consolidation) verifying idempotent structural derivation, `recompute: false` vs. `recompute: true` semantics on both `Trajectory` and `Session` (including preserving explicit timestamps and `final_metrics` when nothing can be derived), non-renumbering of non-1-based `step_id`s, multi-level Delta chains & chronological `child_trajectory_ids` tie-breaking, multi-level lineage trees & native-only `Session.final_metrics`, external-parent preservation, nested `CanonicalMultiAction` + orthogonal `mcp` + compaction step-range resolution, and all-or-nothing `total_cost_usd` / uniform `cost_source` / `Action.metrics` / `GranularTokenUsage` rollups:
  1. `basic-structural-and-metrics`
  2. `cost-and-action-metrics`
  3. `delta-chain-and-child-order`
  4. `missing-external-parent`
  5. `nested-multi-and-compaction`
  6. `preserve-existing` (`recompute: false`, default)
  7. `recompute-overwrite` (`recompute: true`)
  8. `session-recompute-overwrite` (`recompute: true`)
  9. `tree-and-native-session-metrics`
- **`v2/reader/<case>/`** (`input.atif-e.jsonl` → `expected.atif-e.jsonl` or `input.atif.jsonl` → `expected.atif.jsonl`): Golden lenient-reader pairs (5 cases) exercising Universal Reader Requirements and crash-tolerant `events` ingestion:
  1. `headerless-events`: Headerless `events` stream whose line 1 has `type: "event"`, synthesizing a canonical `meta` header on re-emission (`reader-headerless-stream`)
  2. `protojson-ints`: `protojson` decimal-string integer fields (and token ID arrays) coerced and re-emitted as canonical JSON numbers (no findings)
  3. `repeated-meta`: Repeated compatible `type: "meta"` records from concatenated shards (`reader-repeated-meta`)
  4. `truncated-final-line`: Unterminated, unparseable final line ignored in crash-tolerant `events` ingestion (`reader-truncated-tail`)
  5. `unknown-record-and-meta-field`: Unrecognized record `type: "future_checkpoint"` skipped (`reader-skipped-unknown-record`) while preserving unknown `DocumentMeta` fields (`allow_unknown_meta_fields: true`)

## Semantic Conformance Comparator Contract

Golden `trajectories` pair runners (`v2/consolidation/`, `v2/hydration/`) compare parsed NDJSON documents semantically rather than by brittle raw bytes or global line order:

1. **Wire-ordering invariants**: Verify line 1 is `type: "meta"`, `session` precedes all `trajectory` records for the same `session_id`, every `trajectory` precedes its `step` records, every Delta child (`parent_steps_excluded: true`) follows its `parent_trajectory_id` in the same file, and `step_id` values per trajectory are strictly contiguous and ascending.
2. **Identity-keyed record matching**: Match `session` records by `session_id`, `trajectory` records by `trajectory_id`, `step` records by `(trajectory_id, step_id)`, and `extension` records in input order per `extension.namespace` (allowing valid wire-order variations such as interleaved steps or reordered independent trajectories). Object key order is ignored.
3. **Invariant-based `meta.manifest` comparison**: When `meta.manifest` is present, verify every manifest entry references an existing body `session` or `trajectory`, every field present on a manifest entry agrees with the authoritative body record under the same semantic comparator, and large catalogs (`system_instructions`, `tools`, `skills`, `mcp_servers`, `subagents`) are omitted — do not pin a single fixed subset of preview fields.
4. **Optional `SessionRecord` handling**: When the input document contains no explicit `session` record (or, in consolidation, no `{ session }` patch event) for a `session_id`, omitting a synthesized `SessionRecord` is valid; if emitted, its fields must match `expected`.
5. **Numbers & float tolerance**: `bool` is strictly distinct from numbers (`true != 1`, `false != 0`); integers compare with exact equality; floating-point numbers (and mixed `int`/`float`) compare within `rel_tol=1e-9, abs_tol=1e-12` (so cross-language summation order or ULP differences do not cause false failures).
6. **Parsed UTC-instant timestamps**: RFC 3339 `Timestamp` fields (`start_time`, `end_time`, `timestamp`, `decision_time`, `expire_time`, and `create_time` unless ignored on dynamic consolidation) compare by parsed UTC instant (supporting fractional-second normalization, offsets, `Z`, and UTC leap seconds).
7. **Optional empty arrays**: Absent optional array fields compare equal to `[]` so `protojson`-based SDKs match canonical emitters that serialize `ancestor_trajectory_ids: []` on root trajectories. This relaxation MUST NOT apply inside opaque `JsonObject` / `Extensions` subtrees keyed by: `annotations`, `arguments`, `data`, `extensions`, `headers`, `input_schema`, `output_schema`, `parameters`, `requested_schema`.

Lenient-reader pairs (`v2/reader/`) compare parsed JSON records line-by-line preserving exact line sequence, key presence, and exact timestamp strings (`bool != int`).

## Known Spec Errata (Immutable `spec/v2.0/`)

Because `spec/v2.0/` has `status: "final"` and is strictly immutable, discrepancies between the informative reference example files (`spec/v2.0/examples/session.atif-e.jsonl` and `spec/v2.0/examples/session.atif.jsonl`) and the normative prose in `spec/v2.0/SPEC.md` are preserved untouched in `spec/v2.0/examples/` and corrected in `conformance/v2/consolidation/`:

1. **Missing pass-through extension in `spec/v2.0/examples/session.atif-e.jsonl`**: Line 9 of `spec/v2.0/examples/session.atif.jsonl` emits a standalone `com.example.annotation` `extension` record that has no corresponding input line in `spec/v2.0/examples/session.atif-e.jsonl`. `conformance/v2/consolidation/basic-session/input.atif-e.jsonl` includes that input `extension` record so pass-through behavior is tested faithfully.
2. **Omitted `ancestor_trajectory_ids: []` on root `traj-1` in `spec/v2.0/examples/session.atif.jsonl`**: Normative `SPEC.md` specifies `ancestor_trajectory_ids: []` on root trajectories. `conformance/v2/consolidation/basic-session/expected.atif.jsonl` includes `ancestor_trajectory_ids: []` on `traj-1`.
3. **Omitted inherited `environments` on displaced child branches in `spec/v2.0/examples/session.atif.jsonl`**: Normative Phase 1 step 3 clones Phase 2 state immediately after `fork_event` (and `SPEC.md` Appendix A notes `environments` are "inherited by branches"). Both `conformance/v2/consolidation/basic-session/expected.atif.jsonl` (`traj-1#retry-1`) and `conformance/v2/consolidation/branching-rewind/expected.atif.jsonl` (`traj-rw#rewind-1`) include inherited `environments`.

## Conformance Clarifications (20-Row Ambiguity Register)

The table below pins cross-language SDK behavior for every underspecified edge case in `ATIF-v2.0` (targeted for a future `v2.0` erratum or `v2.1` clarification):

| # | Topic | Spec Text | Reference Fixture Behavior | Pinned Conformance Decision |
| :--- | :--- | :--- | :--- | :--- |
| 1 | Child `environments` inheritance | Phase 1 clones state after fork; Appendix A: "inherited by branches". | Original examples omitted `environments` on `#retry-1` / `#rewind-1`. | Displaced branches inherit `environments` (and all other pre-fork `R1` trajectory fields); conformance goldens updated, spec example logged as erratum. |
| 2 | Root `ancestor_trajectory_ids` | `[]` on root trajectories. | Missing in original `basic-session`, present in `branching-rewind` and `parallel-tools-out-of-order`. | Emit `ancestor_trajectory_ids: []` on roots; comparator treats absent non-opaque arrays as equal to `[]` for `protojson` SDK parity. |
| 3 | Pass-through `extension` in `basic-session` | `extension` records pass through consolidation. | Present in output, absent in `spec/v2.0/examples/session.atif-e.jsonl`. | Added to `conformance/v2/consolidation/basic-session/input.atif-e.jsonl`; spec example logged as erratum. |
| 4 | `event.response_id` → `Step.metrics.response_id` | Not stated explicitly. | Copied when `Step.metrics` is present; omitted in `SPEC.md` intro Paired Example when no metrics exist. | Copy `event.response_id` into `Step.metrics.response_id` **only** when `Step.metrics` is already present (and `metrics.response_id` is unset); never fabricate an empty `StepMetrics`. |
| 5 | `total_cost_usd` & `cost_source` rollup | Not stated explicitly. | Omitted in `basic-session` session rollup where 2 of 3 metric-bearing steps are priced. | All-or-nothing: emit `total_cost_usd` only when **every** rolled-up `StepMetrics` (including `Action.metrics`) has `cost_usd` set; emit `cost_source` only when `total_cost_usd` is emitted and all non-null `cost_source` values are uniform. |
| 6 | `meta.manifest` projection fields | `SHOULD` list includes lineage fields and `final_metrics`. | `sessions[]` are full copies; `trajectories[]` carry 10 summary fields. | Pin exact trajectory projection: `parent_trajectory_id`, `parent_reason`, `parent_step_id`, `parent_steps_excluded`, `agent: { name, model: { name } }`, `status`, `step_count`, `first_step_id`, `start_time`, `end_time`. |
| 7 | `SessionRecord` without explicit `session` event | Optional. | Emitted for every envelope `session_id` (`basic-session`, `branching-rewind`). | Emit a `SessionRecord` (hydrated over native steps) for every unique non-empty envelope `session_id` seen on accepted `event` records, even with zero `session` patch events. |
| 8 | Displaced branch counter `k` in `<parent_id>#<reason>-<k>` | Not stated explicitly. | Only `k = 1` appeared in original goldens. | 1-based monotonic counter scoped per `(parent_trajectory_id, parent_reason)` in chronological displacement order (skipping any ID already occupied by an explicit trajectory). |
| 9 | `FinalMetrics.total_llm_calls` | "agent step with model content/metrics" (migration reference). | Counted metric-bearing agent steps. | Honor explicit non-negative integer `extensions["com.harborframework.v1"].llm_call_count` when present; otherwise `1` if `step.metrics` is present or (`step.source == "agent"` and step has non-action model content or `stop_reason`), else `0` (so bare `{ action }` steps without metrics/stop_reason contribute `0`); add `+1` for each `Action` with `action.metrics`. |
| 10 | Derived `Step.start_time` | Not stated explicitly. | Timestamp of the first folded event. | Use explicit `StepEvent.start_time` when supplied on the opening event; otherwise use the opening event's `event.timestamp` verbatim (taking `min` if a later coalesced `StepEvent` supplies an earlier explicit `start_time`). |
| 11 | Empty optional arrays | Omit absent optional fields. | `child_trajectory_ids`, `content`, `actions` omitted when empty. | Omit all empty optional wire arrays (including after explicit `[]` clear-patches such as `tags: []` or `tools: []`) except `ancestor_trajectory_ids: []` on roots (Row 2) and required `CanonicalMultiAction.actions: []` when explicitly cleared. |
| 12 | Trajectory missing `agent.name` / `Action` missing `name` | Required in consolidated `trajectories` documents. | Not covered in original goldens. | Emit faithfully without fabricating names or `"name": null`, and attach `consolidation-missing-agent-name` / `consolidation-missing-action-name` `ERROR` findings. |
| 13 | Delta Mode prefix trim equality | Drop "unchanged" leading prefix steps. | Not covered beyond identical simple prefixes. | Drop the longest leading prefix `1..p` of finalized steps (with discriminators normalized) that are deep-equal to the parent's full pre-trimmed finalized steps, ignoring `original_trajectory_id` and `original_trajectory_reason` provenance stamps; set `parent_steps_excluded: true` iff `p > 0` (and `false` in Self-Contained Mode when pre-fork steps exist). |
| 14 | Float rollup summation order | Not stated explicitly. | `0.0015 + 0.0008`. | Plain IEEE-754 left-fold addition (`total += x`) in serialized step and action encounter order (never compensated summation). |
| 15 | Timestamp precision & comparison | RFC 3339 strings. | Mixed `…Z` and `….500Z` in `parallel-tools-out-of-order`. | Compare via parsed exact integer nanoseconds since Unix epoch (supporting up to 9 fractional digits and UTC `23:59:60` leap seconds); `min`/`max` select an original input string verbatim without reformatting. |
| 16 | Deterministic record emission order | Roots first, children chronological; extensions commonly at EOF. | `meta`, `session`, trunk + steps, child + steps, `extension`. | Emit line-1 `meta`, then `session` records in first-appearance order, then root `trajectory` records (+ contiguous ascending `step` records) in first-appearance order, then child `trajectory` records (+ `step` records) in topological displacement / first-appearance order, then pass-through `extension` (and preserved unknown) records in input order. |
| 17 | Isolated v1 continuation with missing predecessor | Set `parent_trajectory_id`. | Not covered in consolidation goldens. | In `upgrade_v1()`, accept optional caller-supplied `parent_trajectory_id`; otherwise omit when no predecessor pointer is available. |
| 18 | Copied-context steps when concatenating a v1 chain | Not stated explicitly. | Not covered in consolidation goldens. | Drop duplicate `is_copied_context` steps when the predecessor segment is present in the resolved chain; retain and stamp `original_trajectory_id: "(unknown)"` otherwise. |
| 19 | Identifier edge cases in v1 migration | Lists v1.0–1.6 `session_id`-only and v1.7+ `trajectory_id`-only. | Not covered in consolidation goldens. | v1.7+ documents carrying `session_id` only follow the `session_id`-only rule; when both `session_id` and `trajectory_id` are present, preserve both. |
| 20 | Additional `com.harborframework.v1` round-trip keys | Ten documented keys in `references/extensions.md`. | One fixture uses two keys. | Promote v1 `extra` fields by copying (retaining original `extra` verbatim under `extensions["com.harborframework.v1"].extra`) and document any additional SDK round-trip keys in `conformance/v2/migration/README.md`. |

> **Additional Phase 1 / Phase 2 consolidation clarifications:**
> - **`CanonicalMultiAction.actions` partial patches**: When merging an incoming `CanonicalMultiActionPartial` (`multi`) into an existing `multi` action: omitted `actions` (`None`) preserves existing nested actions untouched; non-empty `actions` with the **same length** as existing `actions` merges positionally element-by-element via the `CanonicalAction` merger (so partial `R2` updates like `{ "shell_command": { "exit_code": 0 } }` preserve required variant fields for `CanonicalActionStrict`); differing lengths (including explicit `[]`) replace `actions`.
> - **Unknown `ATIF-v2.x` fields (`model_extra`)**: Survive consolidation at every nesting level using **last non-null value wins** (and prevent folding on `ContentPart` / `ReasoningContent` so no extra field is dropped).
> - **`R3` consecutive `system` compaction coalescing**: Two consecutive `system` compaction events coalesce **only** when the prior compaction has no `summary`, the incoming compaction is a **summary-only follow-up** (`summary` set, and none of `event_id_start`, `event_id_end`, `step_id_start`, or `step_id_end` set), and `boundary` does not conflict. Two consecutive boundary events (such as two `truncate` events with distinct ranges) remain distinct steps.
> - **No-op branch (`after_event_id` equals current active tip)**: When a resolved `branch.after_event_id` already equals the current active `head`, no displaced tip is recorded (preventing spurious split branches if a later rewind moves earlier events off the trunk).
> - **Non-step fork anchor `parent_step_id`**: When `parent_event_id` lands on a non-step event (such as a `{ trajectory }` patch emitted after Step `K`) that appears in no `Step.event_ids` or `Action.event_ids`, `parent_step_id` falls back to `K` (the last parent step opened at or before `parent_event_id`; omitted if `K == 0`) so Delta prefix splicing remains exact even for zero-step displaced children.
> - **Displaced child pre-fork `status` & `final_metrics` reset**: At a non-root fork boundary, pre-fork explicit `TrajectoryPatch.status` and `TrajectoryPatch.final_metrics` are cleared before folding the off-trunk suffix so a displaced branch does not inherit the parent's pre-fork status or summary metrics unless explicitly set again after the fork (otherwise Phase 3 derives them from the child's own steps).
> - **Zero-step child fallback timestamps**: When a displaced branch serializes zero steps (`step_count == 0`), `start_time` and `end_time` fall back to the off-trunk suffix event timestamps (falling back to prefix timestamps only if the suffix has none).
> - **`R9` with a new `response_id`**: When a late `metrics`/`stop_reason`-only `agent` step carries a `response_id` that does not match any existing step via `R5`, `R9` attaches it to the current or most recent `agent` step, preserving an already-set `step.response_id` (or adopting the new `response_id` if unset) and indexing that `response_id` in `steps_by_response_id` for subsequent `R5` lookups.
> - **`OBSERVED` events carrying only `citations` or `error`**: Because `R9` matches strictly when an `agent` `{ step }` carries **only** `metrics` and/or `stop_reason`, an `agent` `{ step }` in `OBSERVED` carrying `citations` or `error` (without a matching `response_id`) opens a new `agent` step via `R10` and transitions to `GENERATING`.

## Canonical Validation & Diagnostic Rule Slugs

Rule slugs are registered in `rules.json` using stable `kebab-case` identifiers so Python, Go, and future SDKs report identical diagnostic identifiers. Slugs are never reused or renamed once finalized.

> **Forward compatibility on newer minor versions (`ATIF-v2.<n>` with `n > 0`):** When `meta.schema_version` declares a newer minor version than `ATIF-v2.0`, validators downgrade forward-compatible extension diagnostics to `INFO` (so `has_errors` remains `false`):
> - Unknown record `type` (`invalid-record-type`) and unknown object fields (`unknown-field`).
> - Extensible string vocabularies/enums (`unknown-enum-value`) — wrong JSON types (e.g., an integer where a string is required) remain `schema-violation` `ERROR`, and `meta.document_type` remains `unknown-enum-value` `ERROR`.
> - Zero known payload / variant checks on `TrajectoryEvent` (`schema-violation`), `ContentPart` (`invalid-content-part`), and `CanonicalAction` (`invalid-canonical-action`) **when unknown keys are present** on that object (genuinely empty objects with no unknown keys, or multiple known payloads/variants, remain `ERROR`).

### Wire Framing, Envelope & Schema (`category: "framing"`)

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `invalid-document-framing` | `ERROR` | Empty document, non-object top-level JSON record, or pretty-printed ATIF v2 JSON (must be single-line NDJSON). |
| `invalid-envelope-id` | `ERROR` | Envelope identifier violation: missing `trajectory_id` on `trajectory`/`step`/non-session `event`; `session` event missing `session_id` or carrying `trajectory_id`; `StepRecord.session_id` (when present) mismatching its parent trajectory's `session_id`. |
| `invalid-json` | `ERROR` | Invalid UTF-8, malformed RFC 8259 JSON syntax, non-finite or overflowed IEEE-754 float (`NaN`, `Infinity`, `1e400`), or excessive nesting depth. |
| `invalid-meta-header` | `ERROR` | Missing mandatory line-1 `type="meta"` record or duplicate `type="meta"` record after line 1. |
| `invalid-record-type` | `ERROR` / `INFO` | Unrecognized record `type` (`ERROR` on `ATIF-v2.0`, `INFO` on newer `ATIF-v2.<n>`), record `type` disallowed for `meta.document_type` (always `ERROR`), or `meta.document_type` mismatching an explicit caller format override (`ERROR`). |
| `invalid-schema-version` | `ERROR` | Missing, non-string, or invalid `meta.schema_version` (must match `^ATIF-v2\.(0|[1-9][0-9]*)$`). |
| `schema-violation` | `ERROR` / `INFO` | Strict JSON Schema violation: missing required field, wrong JSON type (including quoted `protojson` integer strings or `bool` for numbers), explicit `null` on a typed field (outside opaque `JsonObject`/`Extensions` payload values), `minLength` violation, invalid extension namespace syntax (must be a reverse-DNS domain or RFC 3986 URI on both `extensions` map keys and standalone `extension.namespace`), `minimum`/`maximum` violation, decreasing stream-wide `event.seq` (must be monotonically non-decreasing `seq >= previous_seq`), root trajectory contradicting `trajectory_depth == 0` or `ancestor_trajectory_ids == []` when supplied, invalid RFC 3339 `Timestamp`, or `TrajectoryEvent` payload `oneOf` violation (downgraded to `INFO` on newer `ATIF-v2.<n>` only when zero known payloads are set and unknown keys are present). |
| `unknown-field` | `ERROR` / `INFO` | Unknown/unexpected field on a structured ATIF v2 object (`ERROR` on `ATIF-v2.0`, `INFO` on newer `ATIF-v2.<n>` with `n > 0`). |

### Identity, Uniqueness & References (`category: "identity"`)

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `duplicate-action-id` | `ERROR` | Duplicate `action_id` declaration within the same `trajectory_id` across distinct steps (or repeated within the same `actions[]` array). In `events` streams, re-sending/upserting the same `action_id` across coalesced `step` events belonging to the same logical step (consolidation rules `R5` matching `response_id` and `R7` open `GENERATING` step) and `R2` standalone `{action}` updates remain valid. |
| `duplicate-event-id` | `WARNING` | Duplicate `[trajectory_id, event_id]` (or `[session_id, event_id]` for session events) in an `events` stream (deduplicated during Phase 1 consolidation). |
| `duplicate-record-id` | `ERROR` | Duplicate `trajectory_id` across `trajectory` records (or duplicate `session_id` across `session` records) in a `trajectories` document. |
| `invalid-branch` | `ERROR` | `event.branch` constraint violation: `branch` paired with `action`, `session`, or `trajectory`, or `branch.after_event_id` not referencing an earlier `step`/`action` event or standalone `branch` alias in the same `trajectory_id` (off-`prev` `{ trajectory }` patch events are not branch targets). |
| `invalid-environment-name` | `ERROR` | `environments[].name` missing/empty when `len(environments) > 1`, or duplicate `environments[].name` within the same `environments` array. |
| `unresolved-action-ref` | `ERROR` | `ContentPart` with `action_id` (`type="action"`) does not resolve to an `Action` in the same `Step.actions[]` (`trajectories`) or the same logical step (`events`). |

### Record Ordering, Counts & Lineage (`category: "ordering"`)

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `lineage-cycle` | `ERROR` | Cycle detected in `parent_trajectory_id` lineage edges (non-DAG trajectory graph). |
| `missing-delta-parent` | `ERROR` | Delta Mode `parent_steps_excluded=true` without an earlier in-file `trajectory` record for `parent_trajectory_id`. |
| `non-contiguous-step-id` | `ERROR` | Non-contiguous or invalid starting `step_id` (must start at `first_step_id`, or `1` for non-delta trajectories when omitted, increment by `+1`, and for Delta Mode `parent_steps_excluded=true` inherit contiguous steps `1..prefix_end` from the parent chain). |
| `session-after-trajectory` | `ERROR` | `session` record appeared after a `trajectory` record carrying the same `session_id`. |
| `step-before-trajectory` | `ERROR` | `step` record appeared before its parent `trajectory` record. |
| `step-count-mismatch` | `ERROR` | `first_step_id` present when `step_count == 0`, or declared `trajectory.step_count` differs from the serialized `step` record count. |

### Semantics, Metrics, Ranges & Vocabularies (`category: "semantics"`)

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `chronology-inversion` | `WARNING` | Chronology violation (`start_time > end_time` on session/trajectory/step/action, or step `start_time` moving backward within a trajectory). |
| `integer-out-of-range` | `ERROR` | Integer value outside its `atif.proto` wire range (signed `int32` `[-2^31, 2^31 - 1]` or signed `int64` `[-2^63, 2^63 - 1]`). |
| `invalid-canonical-action` | `ERROR` / `INFO` | `CanonicalAction` single-variant exclusivity violation, `type` mismatch, missing `type` in `CanonicalActionStrict` (`trajectories`), or missing required variant fields in `CanonicalActionStrict` (including nested `multi.actions`; zero known variants with unknown keys present is downgraded to `INFO` on newer `ATIF-v2.<n>`). |
| `invalid-content-part` | `ERROR` / `INFO` | `ContentPart` single-payload exclusivity violation, missing `type` in consolidated `trajectories` documents, `type` mismatch with payload key, or `source.media_type` prefix mismatch with `type` (zero known payloads with unknown keys present is downgraded to `INFO` on newer `ATIF-v2.<n>`). |
| `invalid-sha256-urn` | `ERROR` | Malformed `Sha256Urn` digest not matching `^urn:sha256:[0-9a-f]{64}$`. |
| `non-inclusive-tokens` | `ERROR` | Inclusive token accounting violation: `cache_read_tokens`/`cache_write_tokens` require `input_tokens` (`input_tokens >= cache_read_tokens + cache_write_tokens`), and `reasoning_tokens` requires `output_tokens` (`output_tokens >= reasoning_tokens`), including `total_*` on `FinalMetrics` and `GranularTokenUsage`. |
| `unknown-enum-value` | `ERROR` / `INFO` | Closed vocabulary violation outside the schema `enum` (`document_type` always `ERROR`; extensible vocabularies `source`, `executor`, `ContentPart.type`, `TruncationInfo.strategy`, `FileScope`, `ApprovalInfo.decision`/`authority`, `CanonicalAction.type`, `CanonicalSyntheticContext.source`, `CanonicalFileWrite.operation` are `ERROR` on `ATIF-v2.0` and `INFO` on newer `ATIF-v2.<n>`). |

### ATIF v1.x Archival Spec Rules (`category: "v1"`)

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `v1-invalid-content-part` | `ERROR` | Invalid `ContentPart`, `ImageSource`, or `AudioSource` (including `audio` version gate `>= ATIF-v1.8`, MIME allowlists and v1.8 aliases, non-negative `duration_sec`, and media path/URL format). |
| `v1-invalid-llm-call-count` | `ERROR` | Invalid `Step.llm_call_count` (non-integer, negative, or `0` paired with `metrics` or `reasoning_content` on an `agent` step). |
| `v1-invalid-schema-version` | `ERROR` | Missing or invalid ATIF v1.x `schema_version` (must be `ATIF-v1.0`..`ATIF-v1.8`). |
| `v1-invalid-session-id` | `ERROR` | Missing required non-empty `session_id` in `<= ATIF-v1.6`, or non-string `session_id`/`trajectory_id`. |
| `v1-invalid-step` | `ERROR` | Missing or empty `steps`, non-sequential `step_id` (`1..N`), invalid `source`, agent-only fields on non-agent steps, invalid archival ISO 8601 `timestamp` (accepts date-only `YYYY-MM-DD`, `T` or space date-time separator, and colon-less timezone offsets such as `+0000`, while rejecting impossible calendar dates like `2026-02-30`), or invalid step/metrics field types. |
| `v1-invalid-subagent-ref` | `ERROR` | Invalid `subagent_trajectory_ref` (`>= ATIF-v1.7` missing both `trajectory_id` and `trajectory_path`, or unresolved embedded `trajectory_id`) or invalid `subagent_trajectories` (missing/empty or duplicate `trajectory_id`). |
| `v1-invalid-tool-or-observation` | `ERROR` | Invalid `tool_calls` or `observation` (including `ObservationResult.source_call_id` not matching any `tool_call_id` in `step.tool_calls`). |
| `v1-invalid-trajectory` | `ERROR` | Missing or invalid `agent` (`name`, `version`), invalid top-level/metrics structural field, or unexpected extra field (`extra: "forbid"`). |

### Reader Recovery Rule Slugs (`category: "reader"`)

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `reader-headerless-stream` | `INFO` | Accepted a headerless `events` stream whose first record has `type="event"`. |
| `reader-repeated-meta` | `INFO` | Ignored a repeated compatible `type="meta"` record in an `events` stream (concatenated shards). |
| `reader-replaced-surrogate` | `WARNING` | Replaced lone UTF-16 surrogate escape(s) (`U+D800`–`U+DFFF`) with `U+FFFD`. |
| `reader-skipped-unknown-record` | `INFO` | Skipped a record with an unrecognized `type` under `unknown="skip"`. |
| `reader-stripped-bom` | `INFO` | Stripped a leading UTF-8 BOM (`0xEF 0xBB 0xBF`) on line 1. |
| `reader-truncated-tail` | `WARNING` | Ignored an unterminated or JSON-unparseable final line (or a truncated gzip `EOFError` tail) in an `events` stream. |

### Consolidation Diagnostic Rule Slugs (`category: "consolidation"`)

> **Note on `Finding.line`:** During consolidation (`StreamConsolidator` / `consolidate()`), `Finding.line` (when populated) records the **1-based fed-record sequence index** rather than the physical file line number; the two may differ on headerless streams or streams where repeated `meta` lines or unknown records were dropped before consolidation.

| Rule Slug | Severity | Condition |
| :--- | :--- | :--- |
| `consolidation-branch-ignored` | `WARNING` | `event.branch` paired with `action`, `session`, or `trajectory` payload; branch directive ignored while keeping the payload. |
| `consolidation-duplicate-event-id` | `WARNING` | Duplicate `[trajectory_id, event_id]` (or `[session_id, event_id]` for `session` events) deduplicated during Phase 1 consolidation (first-seen wins). |
| `consolidation-invalid-event-payload` | `ERROR` | Malformed or missing envelope/payload on an `event` record encountered during consolidation (e.g., empty `event_id`, missing `trajectory_id` on non-session event, missing `session_id` or unexpected `trajectory_id` on `session` event, multiple mutually exclusive payloads, empty `action_id`, zero known payload keys on `ATIF-v2.0`, or a repeated `meta` record declaring a conflicting `schema_version`). |
| `consolidation-missing-action-name` | `ERROR` | Consolidated `Action` never received a required `action.name`; emitted faithfully without fabricating a name. |
| `consolidation-missing-agent-name` | `ERROR` | Consolidated `Trajectory` never received a required `agent.name`; emitted faithfully without fabricating a name. |
| `consolidation-unknown-branch-target` | `WARNING` | `event.branch.after_event_id` did not match an earlier event (or standalone-branch alias) in the same `trajectory_id`; fell back to appending linearly at the active tip. |

## Running the Reference Validator

From the repository root:

```bash
(cd scripts && npm ci && node validate-spec.mjs)
```

Implementations of the Three-Phase Stream Consolidation Algorithm should additionally iterate over every case directory under `conformance/v2/consolidation/<case>/`, consolidate `input.atif-e.jsonl` using `self_contained` from `case.json` (`false` when omitted), assert emitted diagnostic rule slugs match `case.json` `rules` (`[]` when omitted), and assert semantic equivalence against `expected.atif.jsonl` (ignoring `meta.create_time`). Hydration implementations should iterate over every case directory under `conformance/v2/hydration/<case>/`, hydrate `input.atif.jsonl` using `recompute` from `case.json` (`false` when omitted), assert semantic equivalence against `expected.atif.jsonl`, and verify idempotence. Lenient-reader implementations should iterate over `conformance/v2/reader/<case>/`, load `input.*`, assert emitted finding rule slugs match `case.json` `rules` (`[]` when omitted), and assert canonical re-emission matches `expected.*`.

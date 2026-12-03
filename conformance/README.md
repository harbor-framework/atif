# ATIF Conformance Test Suite

This directory contains the language-agnostic conformance test suite for the **Agent Trajectory Interchange Format (ATIF)**. Test cases are discovered directly from the filesystem using a **folder-per-case** layout (`<suite>/<case>/`) — there is no central manifest file. Any SDK, validator, harness exporter, or stream consolidator implementing ATIF v1.x or ATIF v2.0 can traverse `conformance/` to verify spec compliance.

## Structure

- **`rules.json`**: Canonical machine-readable registry of kebab-case validation, reader, consolidation, and migration rule slugs (`schema_version: "1.0"`, mapping each slug to `{ "category", "severities", "summary" }`).
- **Folder-per-case layout (`<suite>/<case>/`)**:
  - Case directory names match `^[a-z0-9][a-z0-9._-]*$` and are sorted deterministically in ASCII order.
  - Canonical case IDs are the directory path relative to `conformance/` (for example, `v1/valid/minimal-v1.0` or `v2/consolidation/basic-session`).
  - Required fixture files per case directory:
    - `input.<ext>` — `input.json` for `v1/{valid,invalid}/`, `input.atif-e.jsonl` for `v2/events/{valid,invalid}/` and `v2/consolidation/`, and `input.atif.jsonl` for `v2/trajectories/{valid,invalid}/`.
    - `expected.atif.jsonl` — golden consolidated output for `v2/consolidation/<case>/`.
  - Optional metadata files per case directory:
    - `case.json` — optional JSON object with allowed keys `description` (non-empty string summarizing the invariant exercised) and `rules` (array of unique rule slugs registered in `rules.json`). Omitting `case.json` uses defaults (no expected rules or flags).
    - `NOTES.md` — optional human-readable background notes for complex cases.
  - Unexpected loose files, subdirectories, or symlinks anywhere under `conformance/` are rejected by `scripts/validate-spec.mjs`.

### Suites

- **`v1/valid/<case>/` & `v1/invalid/<case>/`** (`input.json`): ATIF v1.x trajectory vectors (22 valid, 28 invalid): v1.0 minimal trajectories; v1.6 multimodal images (`media_type` allowlist, relative/absolute/URL path forms, `ContentPart` discriminator rules, empty text parts, explicit `null` `ObservationResult.content`) and pre-v1.7 `session_id`-only `SubagentTrajectoryRef`; v1.7 `llm_call_count` bounds & deterministic `llm_call_count: 0` dispatch rules, `ToolCall.extra` & `ObservationResult.extra`, optional/run-scoped `session_id`, embedded `subagent_trajectories` (`trajectory_id` presence, uniqueness, and recursive validation), and external vs. embedded `SubagentTrajectoryRef` resolvability; v1.8 canonical audio MIME types, documented audio MIME aliases, non-negative `duration_sec`, and audio parts inside observations; plus strict unknown-field (`extra: "forbid"`) and structural negative vectors. Note: `validateV1Document()` in `scripts/validate-spec.mjs` checks keys against the union of v1.x fields while version-gating `session_id` (`<= 1.6`), `subagent_trajectory_ref` resolvability/lookup (`>= 1.7`), and `audio` `ContentPart` (`>= 1.8`).
- **`v2/events/valid/<case>/` & `v2/events/invalid/<case>/`** (`input.atif-e.jsonl`): ATIF v2.0 append-only `events` streams (7 valid, 6 invalid), exercising line-1 `meta`, `EventBranch` rollbacks and root branches, out-of-order parallel tool calls, multi-environment `EnvironmentDefinition[]`, closed `Action.executor` planes, canonical actions (`file_read`/`file_write`/`file_delete` SHA-256 digests, `message_send`/`message_read`, orthogonal `mcp`), blobs/truncation, and compaction.
- **`v2/trajectories/valid/<case>/` & `v2/trajectories/invalid/<case>/`** (`input.atif.jsonl`): ATIF v2.0 consolidated `trajectories` documents (5 valid, 5 invalid), exercising `meta.manifest`, standalone single-trajectory runs, multi-trajectory lineage, Delta Mode `parent_steps_excluded`, `Step.agent_name`, `Step.citations`, `StepMetrics.duration_ms`, `Step.compaction`, and official `com.harborframework.*` extensions.
- **`v2/consolidation/<case>/`** (`input.atif-e.jsonl` → `expected.atif.jsonl`): Golden pairs (3 cases) testing the normative Three-Phase Stream Consolidation Algorithm:
  1. `basic-session`: Reference end-to-end session with a cancelled retry (`traj-1#retry-1`)
  2. `branching-rewind`: Explicit standalone `EventBranch` rollback (`reason: "rewind"`) producing Delta child lineage (`traj-rw#rewind-1`)
  3. `parallel-tools-out-of-order`: Parallel tool calls completing out of order with zero phantom branches

## Running the Reference Validator

From the repository root:

```bash
(cd scripts && npm ci && node validate-spec.mjs)
```

Implementations of the Three-Phase Stream Consolidation Algorithm should additionally iterate over every case directory under `conformance/v2/consolidation/<case>/`, consolidate `input.atif-e.jsonl`, and assert deep equality against `expected.atif.jsonl` (ignoring `meta.create_time`).

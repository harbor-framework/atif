# ATIF v2.0 Migration Conformance Suite (`v2/migration/`)

This suite defines language-agnostic golden vectors for lossless bidirectional migration between **ATIF v1.0–v1.8** (`input.json`) and **ATIF v2.0** (`expected.atif.jsonl`), anchored to [`spec/v2.0/references/v1-migration.md`](../../../spec/v2.0/references/v1-migration.md) and [`spec/v2.0/references/extensions.md`](../../../spec/v2.0/references/extensions.md).

## Case Directory Layout

Each case directory `conformance/v2/migration/<case>/` contains:

- `input.json` *(required)*: Valid ATIF v1.0–v1.8 JSON trajectory.
- `expected.atif.jsonl` *(required)*: Valid hydrated ATIF v2.0 `trajectories` NDJSON output produced by `upgrade_v1()`.
- `case.json` *(optional)*: Case metadata with allowed keys:
  - `description` (`string`, non-empty): Summary of the migration behavior exercised.
  - `rules` (`string[]`): Expected `migration-*` rule slugs (`category: "migration"` in `conformance/rules.json`). When omitted, zero findings are expected.
  - `roundtrip` (`boolean`, default `false`): When `true`, runners MUST also run `downgrade_to_v1()` on the upgraded document, validate every returned `v1.Trajectory`, and verify semantic round-trip equivalence against `input.json` (and resolved forward continuation segments in `refs/`, when present).
  - `trajectory_id` (`string`, non-empty): Explicit `trajectory_id` override passed to `upgrade_v1()`.
  - `parent_trajectory_id` (`string`, non-empty): Explicit `parent_trajectory_id` passed to `upgrade_v1()` for isolated continuation files without a predecessor pointer.
- `refs/` *(optional)*: Flat directory of valid ATIF v1.x `*.json` documents resolved strictly by filename via `upgrade_v1(..., resolver=...)` for forward `continued_trajectory_ref` chains and external `subagent_trajectory_ref.trajectory_path` entries.
- `NOTES.md` *(optional)*: Human-readable background notes.

## Promote-by-Copy Policy

Every ATIF v1.x `extra` dictionary (`Trajectory.extra`, `Agent.extra`, `Step.extra`, `Metrics.extra`, `FinalMetrics.extra`, `ToolCall.extra`, `ObservationResult.extra`) is preserved **verbatim by copy** under `extensions["com.harborframework.v1"]` (`extra`, `tool_call_extra`, or `observation_extra`). Promoted v2.0 fields (e.g., `agent.system_instructions`, `environments`, `cache_write_tokens`, `reasoning_tokens`, `compaction`) are copies of values in `extra`, eliminating the need for alias-origin markers during round-tripping.

### Metric Alias Precedence (`metrics.extra` & `final_metrics.extra`)

Aliases are evaluated in strict precedence order. Only non-negative signed 64-bit JSON integers (`type(v) is int`, never `bool` or `float`) are eligible for token promotion. Because ATIF v2.0 inclusive token accounting requires `input_tokens` whenever `cache_read_tokens` or `cache_write_tokens` is set (`input_tokens >= cache_read_tokens + cache_write_tokens`) and `output_tokens` whenever `reasoning_tokens` is set (`output_tokens >= reasoning_tokens`, including `total_*` on `FinalMetrics`), promoting `cached_tokens`/`total_cached_tokens` or any highest-precedence `extra` token alias is skipped whenever its enclosing input/output total is unset or exceeded, emitting a `migration-unpromoted-metric-alias` `WARNING` while keeping the value under `extensions["com.harborframework.v1"]` for lossless round-tripping.

| v2.0 Target Field | v1.x `extra` Alias Precedence (first valid non-negative int wins) |
| :--- | :--- |
| `StepMetrics.cache_write_tokens` | `cache_write_tokens`, `cache_write_input_tokens`, `cache_creation_input_tokens`, `cache_creation_tokens` |
| `StepMetrics.reasoning_tokens` | `reasoning_tokens`, `reasoning_output_tokens`, `thoughts_tokens`, `thoughts` |
| `StepMetrics.cost_source` | `cost_source` (non-empty string) |
| `FinalMetrics.total_cache_write_tokens` | `total_cache_write_tokens`, `total_cache_write_input_tokens`, `total_cache_creation_input_tokens`, `total_cache_creation_tokens` |
| `FinalMetrics.total_reasoning_tokens` | `total_reasoning_tokens`, `total_reasoning_output_tokens`, `total_thoughts_tokens`, `total_thoughts` |
| `FinalMetrics.total_duration_ms` | `total_duration_ms` (non-negative finite number, not `bool`) |
| `FinalMetrics.cost_source` | `cost_source` (non-empty string) |

## `com.harborframework.v1` Extension Key Contract

`HarborV1CompatExtension` is open (`[key: string]: unknown` / `extra="allow"`). The Semantic Conformance Comparator verifies all normative ATIF v2.0 fields and the 10 specification-defined keys in `extensions["com.harborframework.v1"]` strictly, while allowing converter-private round-trip keys outside those 10 keys to vary across SDKs — relying on `roundtrip: true` `downgrade_to_v1()` equivalence to prove lossless round-tripping. The tables below document both the 10 specification-defined keys and the additional reference keys used by the Python SDK's golden fixtures.

### Specification-Defined Keys (`extensions.md`)

| Key | Placement | Type | Purpose |
| :--- | :--- | :--- | :--- |
| `schema_version` | `Trajectory` | `string` | Original ATIF v1.x `schema_version` (e.g., `"ATIF-v1.6"`). |
| `omitted_session_id` | `Trajectory` | `boolean` | `true` when `session_id` was omitted on a v1.7+ trajectory (including embedded subagents inheriting the parent's `session_id`). |
| `omitted_trajectory_id` | `Trajectory` | `boolean` | `true` when `trajectory_id` was omitted on the source v1.x trajectory. |
| `llm_call_count` | `Step` | `integer` | Explicit v1.7+ `Step.llm_call_count` (`0`, `1`, or `> 1`). |
| `message_was_string` | `Step` | `boolean` | `true` when `Step.message` was a bare `string` (including `""` on tool-only agent steps); `false` when `Step.message` was an empty or text-only `ContentPart[]` array that would otherwise collapse to a string on downgrade. |
| `continued_trajectory_ref` | `Trajectory` | `string` | Original `Trajectory.continued_trajectory_ref` when an isolated segment's successor was unresolved or stopped on a cycle. |
| `subagent_trajectory_ref` | `Action`, `CompactionInfo` | `object[]` | Original v1.x `SubagentTrajectoryRef` entries (`trajectory_id`, `session_id`, `trajectory_path`, `extra`). |
| `extra` | `Trajectory`, `AgentMetadata`, `Step`, `StepMetrics`, `FinalMetrics` | `object` | Verbatim copy of the source v1.x `extra` object. |
| `tool_call_extra` | `Action` | `object` | Verbatim copy of the source v1.x `ToolCall.extra` object. |
| `observation_extra` | `Action` | `object` | Verbatim copy of the source v1.x `ObservationResult.extra` object (1:1 joins and synthetic observations). |

### Additional Conformance Round-Trip Keys

| Key | Placement | Type | Purpose |
| :--- | :--- | :--- | :--- |
| `original_trajectory_id` | `Trajectory` | `string` | Original v1.x `trajectory_id` when renamed for file-wide uniqueness on collision (or explicit `trajectory_id` override). |
| `embedded_subagent` | `Trajectory` | `boolean` | `true` when the child trajectory originated in its parent's `subagent_trajectories` array (re-embedded on `downgrade_to_v1()`). |
| `embedded_subagent_index` | `Trajectory` | `integer` | 0-based index inside the parent segment's original `subagent_trajectories` array. |
| `embedded_segment_index` | `Trajectory` | `integer` | 0-based continuation segment index owning this embedded subagent (present only on multi-segment chains). |
| `external_trajectory_path` | `Trajectory` | `string` | External `subagent_trajectory_ref.trajectory_path` from which this child trajectory was loaded via `resolver` (kept external, not re-embedded, on downgrade). |
| `omitted_final_metrics` | `Trajectory` | `boolean` | `true` when the source v1.x trajectory omitted `final_metrics` (distinguishes omitted v1 `final_metrics` from values derived during Phase 3 hydration). |
| `continuation_segments` | `Trajectory` | `object[]` | Ordered segment descriptors for concatenated forward `continued_trajectory_ref` chains (`schema_version`, `step_id_start`, `step_id_end`, optional `session_id`, `trajectory_id`, `continued_trajectory_ref`, `dropped_copied_steps`, `agent`, `notes`, `final_metrics`, `extra`). |
| `original_agent_name` | `AgentMetadata` | `string` | Original empty `Agent.name` (`""`) when replaced with `"unknown"` to satisfy v2.0 `minLength: 1`. |
| `empty_tool_definitions` | `AgentMetadata` | `boolean` | `true` when `Agent.tool_definitions` was explicitly `[]` rather than omitted. |
| `raw_tool_definition` | `ToolDefinition` | `object` | Verbatim v1.x `Agent.tool_definitions[i]` dict when it contains non-standard fields (e.g., `strict`, custom `type`, or extra keys). |
| `original_timestamp` | `Step` | `string` | Original archival ISO 8601 `Step.timestamp` string whenever it differed from normalized UTC RFC 3339 `Z`. |
| `raw_reasoning_effort` | `Step` | `number` | Preserves a non-standard negative numeric `reasoning_effort` that cannot map to v2.0 `reasoning_budget` (`minimum: 0`). |
| `empty_tool_calls` | `Step` | `boolean` | `true` when `Step.tool_calls` was explicitly `[]` rather than omitted. |
| `empty_observation` | `Step` | `boolean` | `true` when `Step.observation` was explicitly `{"results": []}`. |
| `compaction_observation` | `CompactionInfo` | `object[]` | Raw `{"result_index", "result"}` entries for a compaction `system` step whose observation carried multiple results, `content`, or `extra`. |
| `original_tool_call_id` | `Action` | `string` | Original `ToolCall.tool_call_id` when uniquified on within-step or cross-step collision (or empty ID). |
| `original_function_name` | `Action` | `string` | Original empty `ToolCall.function_name` (`""`) when replaced with `"unnamed_tool"` to satisfy v2.0 `minLength: 1`. |
| `synthetic_observation` | `Action` | `boolean` | `true` when the `Action` was synthesized for a null-`source_call_id` `ObservationResult` (downgrade checks this flag directly rather than parsing `action_id`). |
| `observation_result_index` | `Action` | `integer` | 0-based index in `Step.observation.results` (recorded only when observation order differs from action order). |
| `observation_content_was_string` | `Action` | `boolean` | `true` when a 1:1 or synthetic `ObservationResult.content` was a bare `string`; `false` when it was a non-empty text-only `ContentPart[]` array. |
| `observation_content_was_empty_list` | `Action` | `boolean` | `true` when a 1:1 or synthetic `ObservationResult.content` was explicitly `[]`. |
| `has_empty_observation_result` | `Action` | `boolean` | `true` when a 1:1 matched `ObservationResult` existed with `content`, `subagent_trajectory_ref`, and `extra` all omitted. |
| `observation_results` | `Action` | `object[]` | Boundary descriptors for 1:N `ObservationResult`s sharing one `tool_call_id`: `{"result_index", "part_count", "content_kind": "none"|"string"|"parts", "subagent_trajectory_ref"?, "extra"?}`. |
| `original_media_type` | `ContentPart` | `string` | Original v1.8 audio MIME alias when normalized from an unvalidated in-memory model instance. |
| `unpromoted_cached_tokens` | `StepMetrics` | `integer` | Original v1.x `Metrics.cached_tokens` preserved when `prompt_tokens` was unset or smaller than `cached_tokens`. |
| `unpromoted_total_cached_tokens` | `FinalMetrics` | `integer` | Original v1.x `FinalMetrics.total_cached_tokens` preserved when `total_prompt_tokens` was unset or smaller than `total_cached_tokens`. |

## Media Path & Subagent Cost Semantics

- **Relative media paths**: `ImageSource.path` (v1.6) and `AudioSource.path` (v1.8) are copied verbatim to `MediaSource.uri` without rewriting relative paths; downstream readers resolve relative URIs against the output document's parent directory (or portable archive root). When `media_root` is passed to `upgrade_v1()`, local relative paths are traversed component-by-component strictly beneath `media_root` using directory file descriptors with `O_NOFOLLOW` (and `O_NONBLOCK` on the leaf before `stat.S_ISREG`, bounded by `MAX_MEDIA_BYTES = 64 MiB`) to attach `source.digest` (`urn:sha256:...`) and `source.size_bytes` without modifying `source.uri`. Remote/inline URIs (`https://`, `http://`, `gs://`, `s3://`, `data:`) are left untouched; `file://` URIs, NUL bytes, absolute paths, `..` segments, and symlinks are rejected with `MigrationError`.
- **`v1` `final_metrics` subagent-cost semantics**: In ATIF v1.x (Harbor convention), `Trajectory.final_metrics.total_cost_usd` may include delegated subagent cost, whereas ATIF v2.0 `Trajectory.final_metrics` covers a trajectory's own steps and `Session.final_metrics` aggregates native steps across trajectories. For single-segment upgrades, `upgrade_v1()` maps and preserves the source v1.x `final_metrics` verbatim on the root `Trajectory` without guessing or subtracting subagent totals (retaining `final_metrics.extra` under `com.harborframework.v1.extra`), while Phase 3 hydration (`recompute=False`) populates `Session.final_metrics` over native steps across all trajectories sharing that `session_id`. For concatenated multi-segment continuation chains, `Trajectory.final_metrics` is recomputed over the concatenated own steps while each segment's original `final_metrics` is preserved inside `com.harborframework.v1.continuation_segments` for lossless downgrade.

## Canonical v1.x Round-Trip Equivalence Contract

Two ATIF v1.x trajectory dicts `actual` and `expected` are **round-trip equivalent** when they compare equal after applying the following normalizations (without modifying opaque `extra`, `arguments`, or `tool_definitions` payload dictionaries):

1. **Drop `null` model fields**: Omit keys whose value is `null` on structured v1.x objects (`Trajectory`, `Agent`, `Step`, `ToolCall`, `Observation`, `ObservationResult`, `SubagentTrajectoryRef`, `ContentPart`, `ImageSource`, `AudioSource`, `Metrics`, `FinalMetrics`).
2. **Normalize `Step.timestamp`**: Convert archival ISO 8601 timestamps to UTC RFC 3339 `Z` (assuming UTC for naive/date-only values), preserving fractional-second digits. Downgrade derives `Step.timestamp` in UTC RFC 3339 `Z` from the current `Step.start_time`; `com.harborframework.v1.original_timestamp` is archival only.
3. **Normalize v1.8 audio MIME aliases**: Map documented v1.8 aliases (e.g., `"audio/mp3"` → `"audio/mpeg"`) to their canonical MIME spelling, matching `atif.v1.AudioSource` parse-time normalization.
4. **Treat `is_copied_context: false` as absent**: Both `false` and omitted map to absent `original_trajectory_id` in ATIF v2.0.
5. **Compare numbers by numeric value with `bool != int`**: For example, `reasoning_effort: 3` equals `3.0`, while `true != 1` and `false != 0`.
6. **Ignore object key order; preserve array order**.

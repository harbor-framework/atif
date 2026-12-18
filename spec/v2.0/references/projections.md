---
title: "ATIF v2.0 Wire (Protobuf) & Warehouse (SQL) Projections"
description: "Normative JSON Schema 2020-12 and Protocol Buffer wire projections, plus an informative SQL/Arrow/Parquet semantic warehouse schema."
atif_version: "2.0"
schema_version: "ATIF-v2.0"
status: "final"
release_date: "2026-11-25"
doc_type: "reference"
order: 30
source_ref: "harbor-framework/harbor#4134"
---

# ATIF v2.0 Wire (Protobuf) & Warehouse (SQL) Projections

*Companion to [ATIF v2.0 Specification](../SPEC.md). The JSON Schema 2020-12 and Protocol Buffer (`atif.proto`) sections are **normative**; the warehouse SQL (`warehouse.sql`) and Arrow/Parquet table projections below are **informative** (non-normative structural reference).*

- **JSON Schema 2020-12**: [`atif-record.schema.json`](../schema/atif-record.schema.json), [`canonical-actions.schema.json`](../schema/canonical-actions.schema.json), [`common-defs.schema.json`](../schema/common-defs.schema.json)
- **Protocol Buffers (`proto3`)**: [`atif.proto`](../schema/atif.proto) (Buf config: [`buf.yaml`](../schema/buf.yaml))
- **Warehouse SQL DDL**: [`warehouse.sql`](../schema/warehouse.sql)

*(For document types, file extensions, and archive packaging, see [Document Types](../SPEC.md#document-types) and [Portable Archive Layout](../SPEC.md#portable-archive-layout).)*

---

## JSON Schema 2020-12 Validation Schemas

Three [JSON Schema Draft 2020-12](https://json-schema.org/draft/2020-12/schema) files validate individual `AtifRecord` NDJSON lines in both `"events"` and `"trajectories"` documents:

- **[`../schema/atif-record.schema.json`](../schema/atif-record.schema.json)**: Top-level `AtifRecord` envelope discriminating on `type` (`"meta"`, `"event"`, `"session"`, `"trajectory"`, `"step"`, `"extension"`).
- **[`../schema/canonical-actions.schema.json`](../schema/canonical-actions.schema.json)**: `CanonicalAction` union covering all 28 `CanonicalActionType` values, orthogonal `mcp` provenance, and `extensions`.
- **[`../schema/common-defs.schema.json`](../schema/common-defs.schema.json)**: Shared definitions (`Sha256Urn`, `ArdUrn`, `Timestamp`, `Principal`, `ErrorInfo`, `ContentPart`, `OutputContentPart`, `BlobReference`, `FieldModification`, `TruncationInfo`, `RedactionInfo`, `StepMetrics`, `FinalMetrics`, `AgentMetadata`, `EnvironmentDefinition`, `ToolDefinition`, `EventBranch`, `Citation`, `ApprovalInfo`, `CompactionInfo`).

These schemas validate **strict `ATIF-v2.0` emission** (including `DocumentMeta.schema_version == "ATIF-v2.0"`, closed `DocumentMeta` keys, and integer fields encoded as JSON numbers). By contrast, readers SHOULD be **lenient by default** unless strict validation is requested — accepting `ATIF-v2.x` minor versions, ignoring unknown fields on `DocumentMeta`, skipping unknown record `type` values, and leniently accepting `protojson` decimal-string integers per [Universal Reader Requirements](../SPEC.md#universal-reader-requirements).

---

## Protocol Buffer Projection (`atif.proto`)

[`../schema/atif.proto`](../schema/atif.proto) maps 1:1 onto the interfaces in [ATIF v2.0 Specification](../SPEC.md) and [Canonical Actions Catalog](./canonical-actions.md).

> [!IMPORTANT]
> **Proto3 JSON Serialization Rules**:
> 1. When serializing or parsing `atif.proto` messages as JSON/JSONL, implementations MUST enable `preserving_proto_field_names = true` so wire keys remain `snake_case`.
> 2. Open string vocabularies (`document_type`, `type`, `source`, `stop_reason`, `status`, `modality`, `scope`, `boundary`, `strategy`) are typed as `string` in `atif.proto` so Proto3 JSON emits lowercase strings identical to the JSON and SQL representations.
> 3. Standard `protojson` serializers quote `int64` values as decimal strings (e.g., `"1200"`); readers SHOULD leniently accept decimal-string integers per [Universal Reader Requirements](../SPEC.md#universal-reader-requirements).

---

## Warehouse Table Projections *(Non-normative / Informative)*

The reference warehouse projection in [`../schema/warehouse.sql`](../schema/warehouse.sql) defines a common **semantic and structural schema** across four core spine tables (`sessions`, `trajectories`, `steps`, `actions`) written in GoogleSQL syntax. Physical layout choices — partitioning, clustering/sorting, indexes, retention/TTL, table versioning, soft deletes, and engine-specific constraints — are intentionally omitted and left to individual deployments.

- Offloaded blobs are external references via `BlobReference` (`uri` / `digest`), not an inline SQL table.
- Top-level `type: "extension"` NDJSON records (`ExtensionRecord`) are intentionally omitted from `warehouse.sql`; consumers define their own tables and keys for out-of-band extension namespaces.
- Derived convenience text columns (`steps.content_text`, `steps.content_reasoning`, `actions.output_text`) are **optional**; deployments may omit them or compute them in views.
- `actions.canonical` is modeled as a strongly typed `STRUCT` for portable dot-notation queries (`canonical.shell_command.exit_code`). Implementations that want to avoid wide sparse structs may instead store `canonical_type` alongside a `JSON` payload column.

### DuckDB Type Equivalents

| GoogleSQL (BigQuery) | DuckDB |
| :--- | :--- |
| `STRING` | `VARCHAR` |
| `INT64` | `BIGINT` |
| `FLOAT64` | `DOUBLE` |
| `BOOL` | `BOOLEAN` |
| `STRUCT<...>` / `ARRAY<T>` | `STRUCT(...)` / `T[]` |

### Arrow / Parquet Type Mapping *(Informative)*

| ATIF Logical Type | Arrow Type | Parquet Physical / Logical Type | Iceberg v2 Type |
| :--- | :--- | :--- | :--- |
| **Timestamp (UTC)** | `Timestamp(Microsecond, Some("UTC"))` | `INT64` `TIMESTAMP(isAdjustedToUTC=true, unit=MICROS)` | `timestamptz` |
| **Unbounded String** | `LargeUtf8` (or `Utf8View`) | `BYTE_ARRAY` (`STRING`) | `string` |
| **JSON Object / Value** | `Utf8` + `ARROW:extension:name=arrow.json` | `BYTE_ARRAY` (`JSON` / `STRING`) | `string` (JSON) |
| **Integer (`int64` / `int32`)** | `Int64` / `Int32` | `INT64` / `INT32` | `long` / `int` |
| **Float (`double`)** | `Float64` | `DOUBLE` | `double` |
| **Schema Evolution** | `PARQUET:field_id` metadata per column | Immutable integer `field_id` | Immutable field ID |

*(Avoid timezone-naive `Timestamp(Microsecond, None)`, which maps to civil `DATETIME` rather than UTC `TIMESTAMP` across lakehouse readers.)*

### Tables and Logical Keys

- **`sessions`**: Optional session-level table (1 row per `session_id`).
- **`trajectories`**: 1 row per `trajectory_id`. `session_id` is nullable for standalone single-trajectory runs.
- **`steps`**: 1 row per `(trajectory_id, step_id)`. Because every branch (subagent, fork, Best-of-N candidate, rewind, or retry) is its own row in `trajectories`, `(trajectory_id, step_id)` is a unique 2-column logical key.
- **`actions`**: 1 row per `(trajectory_id, action_id)`, carrying `step_id` and 0-based `action_index` (position within `Step.actions[]`) to preserve intra-step ordering of parallel actions.

### Example Cross-Harness Analytical Query *(Non-normative)*

```sql
-- Compare native shell command failure rates and per-root-trajectory cost across harnesses
WITH native_shell_stats AS (
  SELECT
    trajectory_id,
    COUNT(action_id) AS shell_commands,
    COUNTIF(COALESCE(errored, FALSE) OR canonical.shell_command.exit_code != 0) AS failed_shell_commands
  FROM actions
  WHERE canonical.type = 'shell_command'
    AND original_trajectory_id IS NULL
  GROUP BY trajectory_id
)
SELECT
  t.agent.name AS agent_name,
  t.agent.model.name AS model_name,
  SUM(COALESCE(s.shell_commands, 0)) AS total_shell_commands,
  SAFE_DIVIDE(SUM(COALESCE(s.failed_shell_commands, 0)), SUM(COALESCE(s.shell_commands, 0))) AS shell_failure_rate,
  AVG(IF(t.parent_trajectory_id IS NULL, t.final_metrics.total_cost_usd, NULL)) AS avg_root_trajectory_cost_usd
FROM trajectories AS t
LEFT JOIN native_shell_stats AS s USING (trajectory_id)
WHERE COALESCE(t.parent_reason, '') NOT IN ('rewind', 'retry')
GROUP BY agent_name, model_name
ORDER BY total_shell_commands DESC;
```

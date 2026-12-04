---
name: atif
description: Agent Trajectory Interchange Format (ATIF v2.0) specification index, schemas, and migration references. Use when reading, generating, validating, consolidating, or migrating ATIF v1.x or v2.0 agent trajectories.
---

# ATIF (Agent Trajectory Interchange Format)

ATIF v2.0 (working draft) is a unified NDJSON standard for AI agent interaction traces with two document modes sharing one `AtifRecord` envelope: append-only runtime **events** (`.atif-e.jsonl`, `document_type: "events"`) and consolidated **trajectories** (`.atif.jsonl` / `.atif.tar.zst`, `document_type: "trajectories"`).
Readers dispatch on line 1 `meta.document_type` (never filename alone), fold event streams deterministically into contiguous `1..N` steps via 3-phase consolidation, and validate lines against JSON Schema 2020-12.
Every page on this site exposes a raw `.md` mirror (append `.md` or send `Accept: text/markdown`).

## Canonical References

| Resource | Location | Purpose |
| :--- | :--- | :--- |
| Core v2.0 Specification (Working Draft) | [`/spec/v2.0/index.md`](/spec/v2.0/index.md) | Dual-mode NDJSON spec, lineage, actions, compaction, blobs |
| Full Docs Bundle | [`/llms-full.txt`](https://atif.harborframework.com/llms-full.txt) | Complete Mintlify site concatenated in Markdown |
| Canonical Actions | [`/spec/v2.0/references/canonical-actions.md`](/spec/v2.0/references/canonical-actions.md) | Normative semantic action overlay catalog (Action.canonical) normalizing tool calls across agent harnesses. |
| Official Extensions | [`/spec/v2.0/references/extensions.md`](/spec/v2.0/references/extensions.md) | Normative schemas for standardized com.harborframework.* extension namespaces covering evaluation grading, RL rollouts, and v1.x round-trip compatibility. |
| Wire & Warehouse Projections | [`/spec/v2.0/references/projections.md`](/spec/v2.0/references/projections.md) | Normative JSON Schema 2020-12 mapping, Protocol Buffer wire serialization rules, and BigQuery/DuckDB/Parquet warehouse table projections. |
| Harness Examples | [`/spec/v2.0/references/harness-examples.md`](/spec/v2.0/references/harness-examples.md) | Non-normative 1:1 streaming translation examples for Claude Code, OpenAI Codex CLI, Cursor CLI, and end-to-end consolidation fixtures. |
| v1.x Migration | [`/spec/v2.0/references/v1-migration.md`](/spec/v2.0/references/v1-migration.md) | Normative format detection and lossless ATIF v1.0–v1.8 to v2.0 field mapping and round-trip rules. |
| Record JSON Schema | [`atif-record.schema.json`](/schema/v2.0/atif-record.schema.json) | Machine-readable schema |
| Canonical Actions Schema | [`canonical-actions.schema.json`](/schema/v2.0/canonical-actions.schema.json) | Machine-readable schema |
| Common Defs Schema | [`common-defs.schema.json`](/schema/v2.0/common-defs.schema.json) | Machine-readable schema |
| Protobuf (`atif.proto`) | [`atif.proto`](https://raw.githubusercontent.com/harbor-framework/atif/main/spec/v2.0/schema/atif.proto) | Machine-readable schema |
| Warehouse DDL (`warehouse.sql`) | [`warehouse.sql`](https://raw.githubusercontent.com/harbor-framework/atif/main/spec/v2.0/schema/warehouse.sql) | Machine-readable schema |
| Reference Fixture (`session.atif-e.jsonl`) | [`session.atif-e.jsonl`](https://raw.githubusercontent.com/harbor-framework/atif/main/spec/v2.0/examples/session.atif-e.jsonl) | Valid v2.0 NDJSON example |
| Reference Fixture (`session.atif.jsonl`) | [`session.atif.jsonl`](https://raw.githubusercontent.com/harbor-framework/atif/main/spec/v2.0/examples/session.atif.jsonl) | Valid v2.0 NDJSON example |
| Latest Finalized v1.8 Specification | [`/spec/v1.8/index.md`](/spec/v1.8/index.md) | Final ATIF v1.x single-document JSON spec |
| v1.x to v2.0 Migration Guide | [`/guides/migrating-from-v1.md`](/guides/migrating-from-v1.md) | Practical upgrade path and breaking changes |
| Master Changelog | [`/spec/changelog.md`](/spec/changelog.md) | Version timeline from v1.0 through v2.0 |

## Quick Validation Checklist

1. Verify line 1 is `{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"|"trajectories",...}}`.
2. Validate each NDJSON line against `/schema/v2.0/atif-record.schema.json` (resolving `$ref` via `canonical-actions.schema.json` and `common-defs.schema.json`).
3. Keep `events` rows (`event`, `extension`) strictly separated from `trajectories` rows (`session`, `trajectory`, `step`, `extension`).

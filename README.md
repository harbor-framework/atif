# Agent Trajectory Interchange Format (ATIF)

[Docs](https://atif.harborframework.com/) · [v2.0 Spec](./spec/v2.0/SPEC.md) · [PyPI (`1.8` / `2.0.0rc1`)](https://pypi.org/project/atif/2.0.0rc1/) · [ATIF & OpenTelemetry](https://atif.harborframework.com/guides/opentelemetry) · [Discord](https://discord.gg/QVvyhRw5UQ)

**ATIF** is an open, vendor-neutral format for recording AI agent runs in one predictable shape—so you can debug, evaluate, query, and train on trajectories across harnesses without writing another parser.

Born in the [Harbor](https://github.com/harbor-framework/harbor) benchmarking ecosystem and built with the wider agent tooling community, ATIF v2.0 uses one dual-mode NDJSON format for **live harness event streaming** (`.atif-e.jsonl`) and **consolidated analytical trajectories** (`.atif.jsonl`). The format ships with matching JSON Schema 2020-12, Protobuf v3, and BigQuery/DuckDB SQL definitions.

## Architecture

![ATIF v2.0 architecture: agent harnesses and OpenTelemetry map into append-only .atif-e.jsonl events, which the ATIF SDK validates, consolidates, hydrates, and migrates into .atif.jsonl trajectories for Harbor, CLI/Explorer tools, evals, and SQL warehouses.](./docs-mintlify/images/architecture.svg)

Harnesses append small JSON lines as events happen (`.atif-e.jsonl`), so a crash never wipes out a run. A deterministic consolidation pass folds those events into numbered steps with colocated tool inputs and outputs (`.atif.jsonl`), ready for viewers, evals, RL pipelines, and SQL.

## Why ATIF Alongside OpenTelemetry?

OpenTelemetry handles live instrumentation and telemetry transport (OTLP spans, logs, and metrics). ATIF is the durable trajectory storage and interchange format built for offline evaluation, replay, SQL analytics, and model training. You can use both together—correlate runs with shared OTel trace IDs via `extensions`, or map OTel telemetry into ATIF trajectories (see the [ATIF & OpenTelemetry guide](https://atif.harborframework.com/guides/opentelemetry) for what works today and ongoing convergence).

## Where to Start

| If you want to... | Use this |
| :--- | :--- |
| **Emit live logs from a Python harness** | Zero-dependency `atif` (`EventWriter` to `.atif-e.jsonl`) |
| **Validate, consolidate, or analyze runs** | `atif[pydantic]` (typed models, consolidation, hydration, validation) |
| **Upgrade existing Harbor v1.x files** | `atif.upgrade_v1()` (lossless v1.0–v1.8 to v2.0 migration) |
| **Convert emitted OTel to ATIF v2** | Custom mapping today (built-in support in progress) — see the [ATIF & OpenTelemetry guide](https://atif.harborframework.com/guides/opentelemetry) |
| **Generate Go, Rust, TypeScript, or Java types** | [`spec/v2.0/schema/atif.proto`](./spec/v2.0/schema/atif.proto) with Buf, or [JSON Schema](./spec/v2.0/schema/atif-record.schema.json) |

## What an ATIF File Looks Like

Every `.atif.jsonl` file is plain newline-delimited JSON—a header line, a trajectory summary, and one line per step (minimal example):

```jsonl
{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"trajectories"}}
{"type":"trajectory","trajectory_id":"traj-1","trajectory":{"status":"completed","agent":{"name":"my-agent","model":{"name":"gemini-4-neon"}}}}
{"type":"step","trajectory_id":"traj-1","step":{"step_id":1,"source":"user","content":[{"type":"text","text":"Run pytest."}]}}
{"type":"step","trajectory_id":"traj-1","step":{"step_id":2,"source":"agent","content":[{"type":"action","action_id":"call_1"}],"actions":[{"action_id":"call_1","name":"Bash","arguments":{"command":"pytest"},"output":[{"type":"text","text":"1 passed"}],"canonical":{"type":"shell_command","shell_command":{"command":"pytest","exit_code":0}}}]}}
```

## Python Quickstart

Install the zero-dependency core for raw NDJSON streaming, or add the `[pydantic]` extra for typed models, validation, consolidation, and v1/v2 migration:

```bash
pip install 'atif==2.0.0rc1'             # zero-dep raw JSONL I/O and EventWriter
pip install 'atif[pydantic]==2.0.0rc1'   # typed v1/v2 models, validation, consolidation, migration
```

```python
import atif
from atif import v2

with atif.EventWriter("run.atif-e.jsonl", auto_seq=True) as writer:
    writer.write(
        v2.EventRecord(
            trajectory_id="traj-1",
            event=v2.TrajectoryEvent(
                event_id="e1",
                timestamp="2026-10-30T12:00:00Z",
                trajectory=v2.TrajectoryPatch(agent=v2.AgentMetadataPatch(name="demo-agent")),
            ),
        )
    )
    writer.write(
        v2.EventRecord(
            trajectory_id="traj-1",
            event=v2.TrajectoryEvent(
                event_id="e2",
                timestamp="2026-10-30T12:00:01Z",
                step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="Run pytest.")]),
            ),
        )
    )

doc = atif.hydrate(atif.consolidate(atif.load("run.atif-e.jsonl")), recompute=False)
atif.dump(doc, "run.atif.jsonl")
findings = atif.validate("run.atif.jsonl")
```

See the full [Python SDK README](./sdks/python/README.md) and [documentation site](https://atif.harborframework.com/) for v1 migration, large-record limits, and canonical action normalization.

## Use with AI Coding Agents

Let your coding agent read the spec and schemas directly instead of hand-writing glue code:

```bash
npx skills add https://atif.harborframework.com
```

Or connect the hosted Docs MCP server at `https://atif.harborframework.com/mcp` ([setup guide](https://atif.harborframework.com/ai-agents)).

## Coming from ATIF v1.x?

ATIF v1.8 stays readable and stable on PyPI (`pip install atif`). The `2.0.0rc1` SDK includes lossless `upgrade_v1()` and `downgrade_to_v1()` helpers, and Harbor plans to keep v1 supported through a dual-write period ahead of switching defaults on April 1, 2027. See the [v1.x to v2.0 Migration Guide](https://atif.harborframework.com/guides/migrating-from-v1).

## Why ATIF v2.0?

- **Dual-Mode Unified NDJSON**: Append-only streaming event logs (`.atif-e.jsonl`) and consolidated multi-trajectory documents (`.atif.jsonl`) share one universal `AtifRecord` envelope and deterministic consolidation semantics.
- **Lineage, Sessions, & Branching**: First-class session graphs, subagent spawning, retries, rollbacks, and context compaction via `EventBranch` and parent trajectory references.
- **Unified `Action` Model & Canonical Catalog**: Separates raw harness tool calls from normalized [`canonical` action semantics](./spec/v2.0/references/canonical-actions.md) (`shell`, `file_read`, `file_write`, `file_delete`, `search`, `web_fetch`, `web_search`, `subagent`, `task`, `elicitation`, `message_send`, `message_read`) and explicit `Action.executor` execution planes.
- **Multi-Environment & Multimodal**: Native support for multiple execution environments (`EnvironmentDefinition[]`), multimodal content parts, content-addressed blob offloading, truncation metadata, citations, and reverse-DNS `extensions`.
- **Machine-Readable & Cross-Language**: Co-maintained [JSON Schema 2020-12](./spec/v2.0/schema/atif-record.schema.json), [Protobuf v3](./spec/v2.0/schema/atif.proto), [Warehouse SQL DDL](./spec/v2.0/schema/warehouse.sql), and a language-agnostic [conformance test suite](./conformance/README.md).

## Quick Links

| Resource | Path | Description |
| :--- | :--- | :--- |
| **ATIF v2.0 Specification** | [`spec/v2.0/SPEC.md`](./spec/v2.0/SPEC.md) | Core normative v2.0 specification (latest) |
| **Canonical Actions Catalog** | [`spec/v2.0/references/canonical-actions.md`](./spec/v2.0/references/canonical-actions.md) | Normalized action kinds, file digests, and MCP provenance |
| **Wire & Warehouse Projections** | [`spec/v2.0/references/projections.md`](./spec/v2.0/references/projections.md) | Protobuf (`atif.proto`) and informative BigQuery/DuckDB/Parquet (`warehouse.sql`) projection guide |
| **Harness Translation Examples** | [`spec/v2.0/references/harness-examples.md`](./spec/v2.0/references/harness-examples.md) | Non-normative Claude Code, Codex CLI, and Cursor CLI translation walkthroughs |
| **ATIF v1.x to v2.0 Migration** | [`spec/v2.0/references/v1-migration.md`](./spec/v2.0/references/v1-migration.md) | Format detection, lossless v1.0–v1.8 → v2.0 upgrade rules, and `com.harborframework.v1` round-trip schema |
| **Machine-Readable Schemas** | [`spec/v2.0/schema/`](./spec/v2.0/schema/) | JSON Schema 2020-12 (`*.schema.json`), `atif.proto`, and `warehouse.sql` |
| **Reference Examples** | [`spec/v2.0/examples/`](./spec/v2.0/examples/) | Streaming (`session.atif-e.jsonl`) and consolidated (`session.atif.jsonl`) fixtures |
| **Legacy v1.8 & History** | [`spec/v1.8/SPEC.md`](./spec/v1.8/SPEC.md) · [`spec/CHANGELOG.md`](./spec/CHANGELOG.md) | Faithful archival snapshots of ATIF v1.0–v1.8 and master version timeline |
| **Conformance Suite** | [`conformance/README.md`](./conformance/README.md) | Language-agnostic valid/invalid and consolidation golden test vectors |
| **Documentation Site** | [`docs-mintlify/`](./docs-mintlify/) | Mintlify documentation site matching `docs.harborframework.com`, synced from `spec/` via `scripts/sync-mintlify.mjs` |
| **SDKs & Tooling** | [`sdks/README.md`](./sdks/README.md) · [`sdks/python/`](./sdks/python/) | Python SDK (`atif`, zero-dep core + `atif[pydantic]`) and multi-language SDK roadmap |
| **RFC Process** | [`rfcs/README.md`](./rfcs/README.md) | Proposal lifecycle, RFC template, and archival RFC index |

## Repository Structure

```text
atif/
├── spec/                  # Immutable finalized specs (v1.0–v1.8, v2.0), schemas, examples, changelogs
├── conformance/           # Language-agnostic folder-per-case test fixtures & rules.json (v1, v2 events/trajectories/consolidation)
├── scripts/               # Spec frontmatter, JSON Schema 2020-12, conformance, SQL DDL, & Mintlify sync scripts
├── docs-mintlify/         # Mintlify documentation site (spec/ pages generated by scripts/sync-mintlify.mjs)
├── sdks/                  # Official SDKs (Python SDK in sdks/python/; Go/TS/CLI roadmap in sdks/README.md)
├── rfcs/                  # Specification proposal lifecycle and RFC template
└── .github/workflows/     # CI workflows for specs/schemas, docs site, and Python SDK
```

## Local Development & Validation

### Validate Specifications, Schemas, & Conformance Suite

```bash
# 1. Lint and compile Protobuf schema
(cd spec/v2.0/schema && buf lint && buf build)

# 2. Validate YAML frontmatter, JSON Schema 2020-12, examples, and conformance suite
(cd scripts && npm ci && node validate-spec.mjs)

# 3. Validate BigQuery/DuckDB warehouse SQL DDL syntax
uv run --with sqlglot python3 scripts/validate-sql.py spec/v2.0/schema/warehouse.sql
```

### Preview & Validate the Documentation Site

```bash
# Verify docs-mintlify/ matches spec/ (run without --check to regenerate)
node scripts/sync-mintlify.mjs --check

# Validate config, MDX, and internal links
(cd docs-mintlify && npx --yes mint@4.3.107 validate && npx --yes mint@4.3.107 broken-links)

# Start local Mintlify preview at http://localhost:3000
(cd docs-mintlify && npx --yes mint@4.3.107 dev)
```

### Run Python SDK Checks

```bash
cd sdks/python
uv sync --dev
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest
```

## Contributing & Governance

ATIF is maintained as an open, community-driven specification designed for vendor-neutral stewardship.

- Read [`CONTRIBUTING.md`](./CONTRIBUTING.md) before opening a pull request.
- Propose specification changes through the [`rfcs/`](./rfcs/README.md) workflow.
- Review [`GOVERNANCE.md`](./GOVERNANCE.md) for maintainer roles, decision-making, and versioning guarantees.
- All participants are expected to uphold our [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md).

## License

Licensed under the [Apache License, Version 2.0](./LICENSE).

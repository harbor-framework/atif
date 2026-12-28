# AGENTS.md

Operational guide for AI coding agents working in `harbor-framework/atif`.

> **Important**: This repository uses `AGENTS.md` as its sole agent-instruction file. Do **not** create `CLAUDE.md` or duplicate agent instruction files.

## Repository Map

| Directory / File | Responsibility |
| :--- | :--- |
| `spec/v1.0/` .. `spec/v1.8/` | Faithful archival snapshots of ATIF v1.x specifications (`SPEC.md`, `CHANGELOG.md`, and `v1.8/examples/`). **Immutable.** |
| `spec/v2.0/` | ATIF v2.0 specification (`SPEC.md`, `CHANGELOG.md`), companion `references/*.md`, machine-readable `schema/` (`atif.proto`, `warehouse.sql`, `*.schema.json`, `buf.yaml`), and `examples/*.jsonl`. **Immutable once finalized.** |
| `spec/CHANGELOG.md` | Master version timeline across all ATIF releases. |
| `conformance/` | Language-agnostic folder-per-case test suite (`rules.json`, `v1/`, `v2/events/`, `v2/trajectories/`, `v2/consolidation/`). |
| `scripts/` | Spec & schema verification and docs sync scripts (`validate-spec.mjs`, `validate-sql.py`, `sync-mintlify.mjs`). |
| `docs-mintlify/` | Mintlify documentation site matching `docs.harborframework.com` (`luma` theme). `spec/`, `schema/`, `snippets/atif-explainer.jsx`, `skill.md`, and `docs.json` are generated from `spec/` and `assets/atif-v2-explainer.html` by `scripts/sync-mintlify.mjs`; authored pages live at `index.mdx`, `explainer.mdx`, and `guides/*.mdx`. |
| `sdks/` | Official SDK packages (`sdks/python/`, `sdks/typescript/`) and multi-language roadmap (`sdks/README.md`). |
| `rfcs/` | Specification proposal workflow (`README.md`) and `TEMPLATE.md`. |
| `.github/workflows/` | CI pipelines: `spec-ci.yml`, `docsite-ci.yml`, `python-sdk-ci.yml`, `typescript-sdk-ci.yml`. |

## Critical Invariants

### 1. Spec Immutability (`status: "final"`)

- Any `spec/vX.Y/` directory whose `SPEC.md` frontmatter has `status: "final"` is **immutable**. Do **not** alter normative prose, schemas, or frontmatter of finalized versions when authoring a new spec version.
- Frontmatter in `spec/**/*.md` MUST only store intrinsic facts known at release time:
  - `status`: strictly `"draft"` or `"final"` (never `"latest"`, `"legacy"`, or `"archived"`).
  - `supersedes`: optional backward-only pointer (omit on `v1.0` and `spec/CHANGELOG.md`).
  - **NEVER** add a `superseded_by` field.
- `scripts/sync-mintlify.mjs` derives **Latest**, **Legacy**, **Archived**, and **Draft** roles, badges, redirects, and banners purely in code by sorting discovered versions.

### 2. Single Source of Truth

- `spec/` is the canonical source of truth and must remain pure, Mintlify-free CommonMark. Never edit generated files under `docs-mintlify/spec/`, `docs-mintlify/schema/`, `docs-mintlify/snippets/atif-explainer.jsx`, `docs-mintlify/skill.md`, or `docs-mintlify/docs.json` by hand — regenerate them with `node scripts/sync-mintlify.mjs` (drift is enforced in CI via `--check`).
- When modifying a `"draft"` spec version, keep normative prose (`SPEC.md`, `references/*.md`), machine-readable schemas (`atif.proto`, `warehouse.sql`, `*.schema.json`), examples, and `conformance/` fixtures strictly synchronized.

### 3. Build & Hygiene Rules

- Never commit local environment or cache files (`node_modules/`, `.venv/`, `__pycache__/`, `.mintlify/`).
- Do **not** create `CLAUDE.md`.
- Keep changes minimal and scoped to the relevant area (`spec/`, `conformance/`, `docs-mintlify/`, `scripts/`, `sdks/`, or `rfcs/`).

## Verification Commands

Run the commands matching the areas you touched before finishing a task:

### Specs, Schemas, & Conformance

```bash
# Protobuf lint & compile
(cd spec/v2.0/schema && buf lint && buf build)

# Frontmatter, JSON Schema 2020-12, examples, and conformance vectors
(cd scripts && npm ci && node validate-spec.mjs)

# BigQuery/DuckDB warehouse SQL DDL parse check
uv run --with sqlglot python3 scripts/validate-sql.py spec/v2.0/schema/warehouse.sql
```

### Documentation Site (`docs-mintlify/`)

```bash
# Regenerate after spec/ edits, then verify drift + Mintlify build & links
node scripts/sync-mintlify.mjs --check
(cd docs-mintlify && npx --yes mint@4.3.107 validate && npx --yes mint@4.3.107 broken-links)
```

### Python SDK (`sdks/python/`)

```bash
(cd sdks/python && uv sync --dev --extra pydantic && uv run --no-sync ruff check . && uv run --no-sync ruff format --check . && uv run --no-sync ty check && uv run --no-sync pytest)
```

### TypeScript SDK (`sdks/typescript/`)

`src/generated/` is generated from `spec/v2.0/`, and `test/generated/` from the spec examples and `conformance/v2/`. Regenerate them with `npm run generate` after an edit there.

```bash
(cd sdks/typescript && npm ci && npm run generate -- --check && npm run lint && npm run typecheck && npm test && npm run build)
```

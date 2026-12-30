# ATIF SDKs & Tooling

This directory hosts official, Apache-2.0-licensed SDKs and tooling for reading, writing, validating, and consolidating **Agent Trajectory Interchange Format (ATIF)** documents.

All official SDKs are validated against the language-agnostic conformance suite in [`conformance/`](../conformance/README.md) and the canonical machine-readable schemas in [`spec/v2.0/schema/`](../spec/v2.0/schema/).

## Roadmap

| Package | Path | Status | Target Scope |
| :--- | :--- | :--- | :--- |
| **Python SDK (`atif`)** | [`sdks/python/`](./python/) | Available (`2.0.0` on PyPI) | Zero-dependency core plus `atif[pydantic]`: ATIF v1.x and v2.0 models, format auto-detection, validation, `.atif-e.jsonl` → `.atif.jsonl` consolidation, hydration, and v1.x ↔ v2.0 migration. |
| **Go SDK** | `sdks/go/` *(planned)* | Planned | Idiomatic Go types and streaming NDJSON readers/writers generated from and aligned with [`spec/v2.0/schema/atif.proto`](../spec/v2.0/schema/atif.proto). |
| **TypeScript SDK** | `sdks/typescript/` *(planned)* | Planned | Zero-dependency TypeScript types, JSON Schema validation bindings, and browser/Node NDJSON utilities for web harnesses and viewers. |
| **ATIF CLI** | [`sdks/python/src/atif/cli/`](./python/src/atif/cli/) | Available (`2.0.0` on PyPI) | `atif` console script (`atif[cli]`): `agents`, `sessions`, `convert`, `sync`, `validate`, `inspect`, and `diff`. |
| **Harness Adapters** | [`sdks/python/src/atif/adapters/`](./python/src/atif/adapters/) | Available (`2.0.0` on PyPI) | Zero-dependency adapters from native logs to ATIF v2.0 events: `antigravity-cli`, `claude-code`, `codex`, `cursor-cli`, and `otel` (OpenTelemetry OTLP traces and GenAI logs) in `2.0.0`, plus `opencode` (on `main` / next release). Third-party adapters register through the `atif.adapters` entry point; see the [Write an Adapter](https://atif.harborframework.com/guides/writing-an-adapter) guide. |

## Conformance Requirement

Every SDK implementation added to this directory MUST run and pass the shared folder-per-case test vectors under [`conformance/`](../conformance/README.md) (with rule slugs registered in [`conformance/rules.json`](../conformance/rules.json)) in CI:

- **v1.x archival compatibility** (`conformance/v1/`) — for SDKs supporting legacy v1.x trajectories
- **v2.0 streaming events validation** (`conformance/v2/events/`)
- **v2.0 consolidated trajectories validation** (`conformance/v2/trajectories/`)
- **v2.0 event-to-trajectory consolidation golden pairs** (`conformance/v2/consolidation/`)

## Contributing a New SDK

If you are interested in starting an official SDK (Go, TypeScript, Rust, etc.) or contributing to the Python SDK extraction, please read [`CONTRIBUTING.md`](../CONTRIBUTING.md) and open an issue to coordinate API conventions and conformance coverage.

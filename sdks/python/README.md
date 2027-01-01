# `atif` — Python SDK for ATIF

Official pure-Python SDK for the **Agent Trajectory Interchange Format (ATIF)** supporting both archival **ATIF v1.0–v1.8** (`atif.v1`, behavior-frozen port of `harbor-framework/harbor@fc76b3a`) and **ATIF v2.0** (`atif.v2`, aligned with [`spec/v2.0/SPEC.md`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/spec/v2.0/SPEC.md)).

- **Zero-dependency core + optional Pydantic extra:** Base `atif` has **no** runtime dependencies (Python `>=3.12`, `py.typed`) and supports format detection (`detect_format`), streaming raw NDJSON/gzip I/O (`iter_raw_records`, `write_raw_records`), `EventWriter` (accepting plain `Mapping` records), `BlobStore`, `Finding`, and `atif.errors` (including `MissingExtraError`). Install `atif[pydantic]` (`pydantic>=2.14.0`) for typed `atif.v1` / `atif.v2` models, typed codec helpers, validation, consolidation, hydration, migration, and normalization.
- **Dual-mode NDJSON + gzip I/O:** Automatic 4-step format detection (`v1_trajectory`, `v2_events` `.atif-e.jsonl`, `v2_trajectories` `.atif.jsonl`), magic-byte gzip decompression, deterministic gzip output (`mtime=0`), zero-dep `iter_raw_records` / `write_raw_records` / `EventWriter`, typed sans-IO `parse_record` / `dump_record`, and crash-tolerant streaming reads.
- **Wire-level rule-engine validation:** Streaming `validate()` and in-memory `validate_document()` emitting structured `Finding` values with canonical `kebab-case` rule slugs from [`conformance/rules.json`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/conformance/rules.json).
- **Pure-fold consolidation & standalone hydration:** Non-destructive, repeatable `StreamConsolidator` / `consolidate()` (Delta Mode & Self-Contained Mode) and idempotent Phase 3 `hydrate()` / `hydrate_trajectory()`.
- **Lossless bidirectional `v1.x ↔ v2.0` migration:** Resolver-backed `upgrade_v1()` (forward `continued_trajectory_ref` chains, embedded & external subagents, sandboxed `media_root` SHA-256 digests, promote-by-copy `com.harborframework.v1` round-trip metadata) and multi-root `downgrade_to_v1()` guaranteed to produce valid `atif.v1.Trajectory` models.
- **Action-scoped canonical normalization:** Opt-in `ActionNormalizer` protocol, `ActionNormalizerChain`, `NoopActionNormalizer`, `fold_tool_name`, and pure `normalize_*_actions()` helpers (built-in cross-harness mapping tables arrive in Wave 2; see [`ROADMAP.md`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/sdks/python/ROADMAP.md)).
- **Harness adapters (`atif.adapters`):** Zero-dependency adapters that turn native agent logs into ATIF v2.0 events for Antigravity (`antigravity-cli`, covering CLI, App, and IDE), Claude Code (`claude-code`), Codex CLI (`codex`), classic OpenHands (`openhands`), Cursor (`cursor-cli`), and OpenTelemetry OTLP traces and GenAI logs (`otel`). Third-party packages add adapters through the `atif.adapters` entry-point group.
- **`atif` command line tool:** `agents`, `sessions`, `convert`, `sync`, `validate`, `inspect`, and `diff`.
- **Lazy import isolation:** Top-level `atif` uses PEP 562 lazy attribute lookup so `import atif.v1` never loads `atif.v2`, and loading ATIF v2 documents never loads `atif.v1`. Model classes live strictly under `atif.v1` and `atif.v2` (never re-exported at top level).
- **Versioning policy:** The SDK follows SemVer independently of spec minor releases; `atif.SCHEMA_VERSION` (`"ATIF-v2.0"`) declares the supported specification version.

## Installation

Requires Python 3.12 or later. The package version follows its own semantic versioning and is independent of the spec version: `atif` 2.0.0 reads and writes ATIF v1.0 to v1.8 and v2.0.

```bash
# Zero-dependency core (EventWriter with dict/Mapping, iter_raw_records, write_raw_records, detect_format, blobs, findings, errors)
uv pip install atif               # or: uv add atif

# Full SDK with Pydantic models, typed I/O, validation, consolidation, hydration, migration, and normalization
uv pip install 'atif[pydantic]'   # or: uv add 'atif[pydantic]'
```

Importing a Pydantic-backed module (`atif.v1`, `atif.v2`, `atif.validation`, `atif.hydration`, `atif.consolidation`, `atif.migration`, `atif.normalization`) or calling a typed codec helper (`load`, `loads`, `load_trajectories`, `dump`, `dumps`, `iter_records`, `write_records`, `parse_record`, `dump_record`) without `pydantic` installed raises `atif.MissingExtraError` (a subclass of both `AtifError` and `ImportError`).

The harness adapters and the `atif` CLI are included in the package.

| Extra | Adds |
| :--- | :--- |
| `atif[pydantic]` | Typed models, validation, consolidation, hydration, migration, and normalization |
| `atif[adapters]` | Harness adapters (no extra dependencies today) |
| `atif[cli]` | The `atif` command line tool and its Pydantic dependency |
| `atif[all]` | Everything above |

## Quickstart

### Zero-Dependency Event Streaming (`atif`)

```python
import atif

with atif.EventWriter("run.atif-e.jsonl", auto_seq=True) as writer:
    writer.write(
        {
            "type": "event",
            "trajectory_id": "traj-1",
            "event": {
                "event_id": "e1",
                "timestamp": "2026-10-30T12:00:00Z",
                "trajectory": {"agent": {"name": "demo-agent"}},
            },
        }
    )

for record in atif.iter_raw_records("run.atif-e.jsonl"):
    print(record["type"], record.get("trajectory_id"))
```

### Load Any ATIF Format

```python
from pathlib import Path
import atif

# Preserve native format (v1.Trajectory | v2.AtifEventsDocument | v2.AtifTrajectoriesDocument)
raw = atif.load(Path("trajectory.atif.jsonl"))

# Or always obtain a consolidated v2.AtifTrajectoriesDocument (auto-upgrades v1, consolidates events)
# Note: `load_trajectories()` invokes `upgrade_v1()` with default options; call `load()` +
# `upgrade_v1(traj, trajectory_id=..., resolver=..., media_root=...)` for custom migration args.
doc = atif.load_trajectories(Path("session.atif-e.jsonl.gz"))
for entry in doc.trajectories:
    print(entry.trajectory_id, entry.trajectory.status, len(entry.steps))
```

### Validate Streams & In-Memory Documents

```python
import atif
from atif.findings import has_errors

findings = atif.validate("session.atif.jsonl")
if has_errors(findings):
    for f in findings:
        print(f.line, f.severity, f.rule_id, f.field_path, f.message)

# Validate an already-loaded document
doc_findings = atif.validate_document(doc)
```

### Large Records (`ReadLimits`)

Streaming readers enforce a 16 MiB default line cap (`atif.ReadLimits()`) to guard against unbounded memory growth. Serializers (`dump()`, `dumps()`, `EventWriter`) do not truncate inline content in Wave 1, so if a producer emits records larger than 16 MiB (for example, a large inline tool output or base64 payload), coordinate an elevated `ReadLimits` when reading or validating:

```python
import atif

large_limits = atif.ReadLimits(max_line_bytes=64 * 1024 * 1024)
doc = atif.load("large-run.atif.jsonl", limits=large_limits)
findings = atif.validate("large-run.atif.jsonl", limits=large_limits)
```

### Produce Events (`EventWriter`), Consolidate, & Hydrate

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
                step=v2.StepEvent(
                    source="user",
                    content=[v2.ContentPartEvent(text="Hello!")],
                ),
            ),
        )
    )

events_doc = atif.load("run.atif-e.jsonl")
consolidated = atif.consolidate(events_doc)  # pass self_contained=True for Self-Contained Mode
hydrated = atif.hydrate(consolidated, recompute=False)
atif.dump(hydrated, "run.atif.jsonl")
```

### Bidirectional `v1.x ↔ v2.0` Migration

```python
from pathlib import Path
import atif

v1_traj = atif.load("legacy/trajectory.json", format="v1_trajectory")
findings: list[atif.Finding] = []

v2_doc = atif.upgrade_v1(
    v1_traj,
    media_root=Path("legacy"),  # sandboxed: rejects abs paths, "..", and escaping symlinks
    on_finding=findings.append,
)
atif.dump(v2_doc, "upgraded.atif.jsonl")

# Downgrade back to a list of validated atif.v1.Trajectory objects
v1_list = atif.downgrade_to_v1(v2_doc, on_finding=findings.append)
```

### Pluggable Canonical Action Normalization

```python
import atif
from atif import v2


class BashNormalizer:
    def normalize(self, action: v2.Action) -> v2.CanonicalAction | None:
        if atif.fold_tool_name(action.name) == "run_bash":
            cmd = (action.arguments or {}).get("command", "")
            return v2.CanonicalAction(
                shell_command=v2.CanonicalShellCommand(command=cmd),
            )
        return None


chain = atif.ActionNormalizerChain([BashNormalizer(), atif.NoopActionNormalizer()])
enriched_doc = atif.normalize_document_actions(v2_doc, chain, overwrite=False)
```

### Convert Native Agent Logs (`atif.adapters`)

```python
from atif import adapters

# File-to-file conversion via the ATIF v2.0 hub (to_format defaults to "atif@2.0")
result = adapters.convert("session.jsonl", "trace.atif.jsonl", from_format="claude-code")
for finding in result.findings:
    print(f"{finding.severity}: {finding.message}")

# Strongly typed ATIF SDK objects (in-memory, no temp files) & zero-dep event streaming
events = list(adapters.iter_events("session.jsonl"))  # plain ATIF-E dicts, zero dependencies
doc = adapters.load("session.jsonl")  # consolidated AtifTrajectoriesDocument (atif[pydantic])

# In-memory raw payloads use iter_events_bytes() / load_bytes().
for info in adapters.list_adapters():
    print(info.format, info.label, info.capabilities)
```

The same conversions are available from the command line (`convert` accepts `-` for stdin and writes to stdout by default; pass `-o FILE` to save, with `.gz` compression and numbered v1 files when downgrading multi-trajectory documents):

```bash
atif agents                                                        # supported adapters and capabilities
atif sessions --from claude-code                                   # recent native sessions (with session IDs)
atif convert session.jsonl --from claude-code -o session.atif.jsonl # omit -o to write to stdout
atif convert --from codex --latest                                 # newest local Codex session -> stdout
atif convert otlp-export.jsonl --to atif-e@2.0 -o run.atif-e.jsonl # zero-dep event stream
atif sync --from claude-code --out ./atif-out                      # sync all sessions from a SessionStore
atif convert trajectory.json                                       # ATIF v1 -> v2 (auto-detected) -> stdout
atif convert session.atif.jsonl --to atif@1 -o trajectory.json     # ATIF v2 -> v1 (numbered if multi-trajectory)
atif validate --strict session.atif.jsonl                          # files, dirs, or '-'; --json for CI
atif inspect session.atif.jsonl
```

For a classic OpenHands `openhands.trajectory.json` event array:

```bash
atif convert openhands.trajectory.json --from openhands --to atif-e@2.0 -o run.atif-e.jsonl
```

The importer links observations by native event cause and matches provider
arguments by call ID, not by position in a multi-call response. It preserves
explicit success and exit-code information in a namespaced extension. Naive
timestamps are treated as UTC with a finding; ambiguous or conflicting links
are reported as system steps rather than guessed or attributed to the agent.
Known native tool actions without provider metadata use their recorded name
and arguments with a finding. Browser/MCP aliases and error/rejection
observations are linked by native cause. Discovery searches an explicitly supplied
directory for files with that name. This adapter does not read the modern
OpenHands SDK journal or promise lossless conversion of arbitrary extras.

To add a harness, see the [Write an Adapter](https://atif.harborframework.com/guides/writing-an-adapter) guide.

## Migrating from `atif==1.8.0` to `2.0.0`

| Area | `atif==1.8.0` (PyPI) | `atif>=2.0.0` |
| :--- | :--- | :--- |
| Python requirement | `>=3.11` | `>=3.12` |
| Pydantic requirement | `>=2.9` | Optional via `atif[pydantic]` (`>=2.14.0`, for per-call `extra=` and `Field(exclude_if=...)`); core `atif` has zero runtime dependencies |
| License | MIT | Apache-2.0 (`LICENSE` + `NOTICE` bundled in sdist/wheel) |
| Versioning policy | `MAJOR.MINOR` tracked spec version | SDK SemVer independent of spec (`atif.SCHEMA_VERSION = "ATIF-v2.0"`) |
| Model namespaces | Flat top-level `atif.*` (17 exports) | Versioned `atif.v1.*` and `atif.v2.*` (top-level `atif` exports functions/types/constants only) |
| Legacy flat submodules | `atif.step`, `atif.content`, `atif.trajectory` | **Removed** — update imports to `atif.v1.step`, `atif.v1.content`, `atif.v1.trajectory` (or `atif.v2.*`) |
| Validator CLI | — | `python -m atif.v1.validator` (Harbor-compatible) |

### Top-Level Import Transition Shims (One Release Cycle)

- **7 ambiguous names** whose shapes differ between v1 and v2 (`Trajectory`, `Step`, `ContentPart`, `FinalMetrics`, `ContentPartType`, `StepSource`, `ReasoningEffort`) raise `ImportError` on `from atif import <Name>` naming both `atif.v1.<Name>` and `atif.v2.<Name>` (preventing silent data loss when loading v1 JSON against permissive v2 models).
- **10 v1-only names** (`Agent`, `AudioMediaType`, `AudioSource`, `ImageMediaType`, `ImageSource`, `Metrics`, `Observation`, `ObservationResult`, `SubagentTrajectoryRef`, `ToolCall`) resolve to `atif.v1.<Name>` with a `DeprecationWarning` pointing to the caller.
- `atif.v2.Trajectory` also guards against v1-shaped dicts (`schema_version: "ATIF-v1.*"` or a `steps` key) and raises a clear `ValueError` pointing to `atif.v1.Trajectory` and `atif.load()`.

### Behavior Differences Between Harbor `fc76b3a` (`atif.v1`) and PyPI `atif==1.8.0`

`atif.v1` is a behavior-frozen port of `harbor-framework/harbor` at commit `fc76b3a07959b41e33f36655be02cf1bcc457ef8` (including `atif.v1.ModelUsage` for direct class-identity aliasing in Harbor):

| Behavior | `atif.v1` (Harbor `fc76b3a`) | PyPI `atif==1.8.0` |
| :--- | :--- | :--- |
| `ObservationResult.source_call_id` missing from `step.tool_calls` | Rejected (`ValidationError`) | Accepted |
| `Trajectory.schema_version` omitted | Accepted (defaults to `"ATIF-v1.8"`) | Rejected |
| `Trajectory.has_multimodal_content()` | Checks `image` / `audio` parts on own steps only | Returns `True` for any list content and recurses into subagents |

For strict archival ATIF v1.x spec compliance (such as `session_id` required on `<= ATIF-v1.6`, `audio` gated to `>= ATIF-v1.8`, and embedded `subagent_trajectory_ref.trajectory_id` resolution), use `atif.validate()`.

## Further Documentation

- [`PORTING.md`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/sdks/python/PORTING.md) — Completed Wave 1 package architecture and upstream Harbor `fc76b3a` inventory.
- [`ROADMAP.md`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/sdks/python/ROADMAP.md) — Wave 2+ backlog, performance follow-ups, and known edge cases.
- [`conformance/README.md`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/conformance/README.md) — Language-agnostic folder-per-case conformance suite and canonical rule slug registry (`conformance/rules.json`).
- [`conformance/v2/migration/README.md`](https://github.com/harbor-framework/atif/blob/f6b5fe4fba9131b2c21c37833a4c99830bbe0584/conformance/v2/migration/README.md) — `com.harborframework.v1` round-trip extension key catalog and v1.x equivalence contract.

## Local Development

Requires Python `>=3.12` and [`uv`](https://docs.astral.sh/uv/).

```bash
cd sdks/python

# Install full SDK (with optional `pydantic` extra) and dev dependencies
uv sync --dev --extra pydantic

# Lint and format check
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .

# Static type check
uv run --no-sync ty check

# Run unit, schema-parity, differential, property, and conformance tests
uv run --no-sync pytest

# Verify zero-dependency core without `pydantic`
uv sync --dev --no-extra pydantic
uv run --no-sync pytest tests/test_no_pydantic.py

# Optional: include the 12-trajectory Harbor fc76b3a round-trip corpus test
uv sync --dev --extra pydantic
ATIF_HARBOR_CORPUS_DIR=/path/to/harbor-fc76b3a uv run --no-sync pytest

# Verify lowest-direct dependency floor resolves and passes tests
uv sync --dev --extra pydantic --resolution lowest-direct
uv run --no-sync pytest
```

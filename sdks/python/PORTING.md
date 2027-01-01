# Porting Inventory & Completed Wave 1 Architecture (`atif`)

This document records the completed Wave 1 extraction of [`harbor-framework/harbor`](https://github.com/harbor-framework/harbor) ATIF v1.x Python code (pinned at commit `fc76b3a07959b41e33f36655be02cf1bcc457ef8`) alongside the full ATIF v2.0 Wave 1 SDK layout under `sdks/python/src/atif/`.

## 1. Completed Wave 1 Package Layout (`sdks/python/src/atif/`)

| Module / Subpackage | Responsibility |
| :--- | :--- |
| `__init__.py` | Lazy PEP 562 facade exporting version-neutral functions, types, and constants (`SCHEMA_VERSION = "ATIF-v2.0"`), plus one-cycle deprecation/disambiguation shims for all 17 PyPI `atif==1.8.0` top-level exports. Model classes stay exclusively inside `atif.v1` and `atif.v2`. |
| `_version.py` | Single-sourced package `__version__` (checked against `pyproject.toml` metadata in `tests/test_import.py`). |
| `errors.py` | `AtifError` exception hierarchy (`AtifDecodeError`, `UnsupportedFormatError`, `UnsupportedVersionError`, `LimitExceededError`, `MigrationError`). |
| `findings.py` | Immutable `Finding` dataclass, `Severity` (`INFO` / `WARNING` / `ERROR`), `filter_findings()`, `has_errors()`. |
| `blobs.py` | Streaming `BlobStore` protocol (Wave 2 truncation & archive seam). |
| `codec.py` | 4-step format detection (`detect_format`, `DetectedFormat`), magic-byte compression sniffing (gzip supported, zstd/tar rejected cleanly), `ReadLimits`, sans-IO `parse_record` / `dump_record`, streaming `iter_records` / `write_records`, strict `EventWriter`, `load`, `load_trajectories`, `loads`, `dump` (atomic temp-file + `fsync` + `mtime=0` gzip), `dumps`. |
| `validation.py` | Wire-level streaming `validate()`, `validate_bytes()`, and in-memory `validate_document()`, `Validator`, `Rule` protocol, `ValidationContext`, and 35 built-in rules registered in [`conformance/rules.json`](../../conformance/rules.json). |
| `hydration.py` | Pure, standalone, idempotent Phase 3 `hydrate()`, `hydrate_trajectory()`, and cycle-safe `TreeIndex` with iterative deep cloning and depth-capped `CanonicalMultiAction` walking (`MAX_CANONICAL_DEPTH = 64`). |
| `consolidation.py` | Pure-fold Phase 1 / Phase 2 `StreamConsolidator` and `consolidate()` (Delta Mode & Self-Contained Mode, repeatable `finalize()`, left-fold IEEE-754 float rollups, `model_extra` forward compatibility, 6 `consolidation-*` diagnostics). |
| `migration.py` | Lossless bidirectional `upgrade_v1()` (forward `continued_trajectory_ref` chain resolution, embedded & external subagents, sandboxed `media_root` SHA-256 hashing, promote-by-copy `com.harborframework.v1` metadata) and multi-root `downgrade_to_v1()` (5 `migration-*` diagnostics). |
| `normalization.py` | Action-scoped opt-in normalization protocol (`ActionNormalizer`, `ActionNormalizerChain`, `NoopActionNormalizer`), Unicode-safe `fold_tool_name()`, and pure `normalize_action()`, `normalize_trajectory_actions()`, `normalize_document_actions()`. |
| `v1/` | Behavior-frozen Harbor `fc76b3a` ATIF v1.0–v1.8 port (`agent`, `content`, `final_metrics`, `metrics`, `observation`, `observation_result`, `step`, `subagent_trajectory_ref`, `tool_call`, `trajectory`, `validator` with `python -m atif.v1.validator`, and `utils` with `ModelUsage`). |
| `v2/` | Paired ATIF v2.0 Pydantic v2 wire & document models: `primitives.py` (`Timestamp`, `ts_key`, `WireInt`, `WireIntList`, `WireModel`, `Role` redaction metadata), `canonical_actions.py` (all 28 variants + `CanonicalMcpProvenance`), `models.py`, `records.py` (`AtifRecord` union + `UnknownRecord`), `documents.py` (`TrajectoryWithSteps`, `AtifEventsDocument`, `AtifTrajectoriesDocument`), and `extensions.py` (lazy `HarborV1CompatExtension` helper). |

## 2. Ported Harbor v1.x Source Files (`src/atif/v1/`)

All 11 model files, 2 utility modules, and 8 unit test modules from `harbor-framework/harbor@fc76b3a` are ported verbatim (with targeted ruff per-file ignores in `pyproject.toml` to keep upstream diffs minimal):

| Upstream Harbor Path | Destination in `sdks/python/` | Status |
| :--- | :--- | :--- |
| `src/harbor/models/trajectories/__init__.py` | `src/atif/v1/__init__.py` | Ported |
| `src/harbor/models/trajectories/agent.py` | `src/atif/v1/agent.py` | Ported |
| `src/harbor/models/trajectories/content.py` | `src/atif/v1/content.py` | Ported |
| `src/harbor/models/trajectories/final_metrics.py` | `src/atif/v1/final_metrics.py` | Ported |
| `src/harbor/models/trajectories/metrics.py` | `src/atif/v1/metrics.py` | Ported |
| `src/harbor/models/trajectories/observation.py` | `src/atif/v1/observation.py` | Ported |
| `src/harbor/models/trajectories/observation_result.py` | `src/atif/v1/observation_result.py` | Ported |
| `src/harbor/models/trajectories/step.py` | `src/atif/v1/step.py` | Ported |
| `src/harbor/models/trajectories/subagent_trajectory_ref.py` | `src/atif/v1/subagent_trajectory_ref.py` | Ported |
| `src/harbor/models/trajectories/tool_call.py` | `src/atif/v1/tool_call.py` | Ported |
| `src/harbor/models/trajectories/trajectory.py` | `src/atif/v1/trajectory.py` | Ported |
| `src/harbor/utils/trajectory_validator.py` | `src/atif/v1/validator.py` (`python -m atif.v1.validator`) | Ported |
| `src/harbor/utils/trajectory_utils.py` | `src/atif/v1/utils.py` (`ModelUsage` class-identical for Harbor aliasing) | Ported |
| 8 Harbor unit test modules (`tests/unit/...`) | `tests/v1/` | Ported |

## 3. Conformance Suite Integration (`conformance/`)

Conformance discovery uses a strict **folder-per-case** layout (`<suite>/<case>/`) with no central index file, backed by the canonical kebab-case rule registry in [`conformance/rules.json`](../../conformance/rules.json) (52 rules across validation, reader recovery, consolidation, and migration):

| Suite | Runner | Coverage |
| :--- | :--- | :--- |
| `conformance/v1/{valid,invalid}/` | `tests/test_conformance.py`, `tests/v1/test_conformance_v1_legacy.py` | Archival v1.0–v1.8 validity & version gates |
| `conformance/v2/events/{valid,invalid}/` | `tests/test_conformance.py` | Streaming `.atif-e.jsonl` wire & semantic rules |
| `conformance/v2/trajectories/{valid,invalid}/` | `tests/test_conformance.py` | Consolidated `.atif.jsonl` wire, ordering, lineage & semantic rules |
| `conformance/v2/reader/` | `tests/v2/test_conformance_reader.py` | Universal lenient-reader recovery & canonical re-emission |
| `conformance/v2/hydration/` | `tests/test_conformance.py` | Standalone Phase 3 hydration goldens & idempotence |
| `conformance/v2/consolidation/` | `tests/test_conformance.py` | Three-phase stream consolidation goldens (Delta & Self-Contained) |
| `conformance/v2/migration/` | `tests/test_conformance.py` | Bidirectional `v1.x ↔ v2.0` migration goldens, `refs/` chains, & round-trip equivalence |
| `conformance/v2/adapters/<agent>/` | `tests/test_conformance.py` | Harness log → trajectories adapter goldens |

## 4. Remaining Downstream Integration

- **Harbor re-integration PR:** Replace `harbor.models.trajectories.*`, `harbor.utils.trajectory_validator`, and `harbor.utils.trajectory_utils` with thin 1-line re-exports pointing to `atif.v1.*`, and alias `harbor.models.agent.context.ModelUsage = atif.v1.ModelUsage` (preserving class identity for Pydantic model fields).
- **Wave 2+ capabilities:** Tracked in [`ROADMAP.md`](./ROADMAP.md).

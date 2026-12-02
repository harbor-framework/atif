# `multi-partial-patch` Derivation Notes

Verifies same-length positional merging of `CanonicalMultiActionPartial.actions` during `R2` so nested partial updates (`exit_code: 0`, `digest`) preserve required fields (`command`, `path`) required by `CanonicalActionStrict`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `agent`. |
| `ev-1` | `{ step }` (`agent`, `m1` with `multi.actions` length 2: `shell_command.command`, `file_read.{scope,path}`) | `R6`: Opens Step 1 (`GENERATING`). |
| `ev-2` | `{ action }` (`m1` `R2` partial patch with `multi.actions` length 2: `shell_command.exit_code`, `file_read.digest`) | `R2`: Positionally merges item 0 (`command` + `exit_code: 0`) and item 1 (`scope` + `path` + `digest`), hydrates nested `type` discriminators (`OBSERVED`). |
| `ev-3` | `{ step }` (`agent`: `"Batch succeeded."`, `completed`) | `R10`: Opens Step 2. |

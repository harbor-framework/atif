# `multi-action-update` Derivation Notes

Verifies `SPEC.md` Phase 2 unkeyed array semantics for `CanonicalMultiActionPartial.actions` during `R2`: a non-null `actions` array of full `CanonicalAction` items replaces the prior array (dropping pre-update `cwd: "/old"` instead of positionally merging), while an omitted `actions` field (`multi: {}`) preserves the existing `actions` array untouched.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `agent`. |
| `ev-1` | `{ step }` (`agent`, `m1` with `multi.actions` carrying `shell_command.{command,cwd}` and `file_read.{scope,path}`) | `R6`: Opens Step 1 (`GENERATING`). |
| `ev-2` | `{ action }` (`m1` `R2` update with full `CanonicalAction` items in `multi.actions`: `shell_command.{command,exit_code}` without `cwd`, `file_read.{scope,path,digest}`) | `R2`: Replaces `multi.actions` completely (`cwd` is not carried over) and sets `reason: "batch finished"` (`OBSERVED`). |
| `ev-3` | `{ action }` (`m1` `R2` update with `output: ["ok"]`, `reason: "batch verified"`, `multi: {}` omitting `actions`) | `R2`: Preserves `multi.actions` untouched while updating `reason` and `output`; Phase 3 hydrates nested `type` discriminators. |
| `ev-4` | `{ step }` (`agent`: `"Batch succeeded."`, `completed`) | `R10`: Opens Step 2. |

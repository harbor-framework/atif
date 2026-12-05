# `compaction-and-folding` Derivation Notes

Verifies `ContentPart` folding, all non-folding guards (`signature`, redacted omitted `text`, `truncated_fields`, `extensions`), `R3` consecutive `system` compaction boundary + summary coalescing, and header-event (`ev-0`) resolution to `step_id_start: 1`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`claude-code`) | `R1`: Pre-Step-1 header event recorded for compaction lookup. |
| `ev-1` | `{ step }` (`user`) | `R3`: Step 1. |
| `ev-2` | `{ step }` (`agent`, `r1`, 2 unsigned reasoning + 1 signed + 1 redacted) | `R6`: Opens Step 2; adjacent unsigned reasoning folds into `"Part A. Part B."`, signed and redacted stay distinct. |
| `ev-3` | `{ step }` (`agent`, `r1`, `"Hello, "`) | `R5`/`R7`: Appends text part. |
| `ev-4` | `{ step }` (`agent`, `r1`, `"world!"`, truncated `"[cut]"`, `"plain"`, extended `"tagged"`) | `R5`/`R7`: `"world!"` folds into `"Hello, world!"`; truncated, plain-after-truncated, and extended parts remain distinct. |
| `ev-5` | `{ step }` (`system`, compaction boundary `ev-0`..`ev-4`) | `R4`: Closes Step 2, opens Step 3 (`IDLE`). |
| `ev-6` | `{ step }` (`system`, compaction summary) | `R3`: Coalesces into Step 3 (`event_ids: ["ev-5", "ev-6"]`); Phase 3 resolves `ev-0` → `step_id_start: 1` and `ev-4` → `step_id_end: 2`. Final step has no `stop_reason`, so derived `status` is `"running"`. |

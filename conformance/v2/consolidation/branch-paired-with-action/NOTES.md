# `branch-paired-with-action` Derivation Notes

Verifies normative `SPEC.md` Streaming & Branching Rule 4: `event.branch` paired with `action` (or `session`/`trajectory`) emits `consolidation-branch-ignored` (`WARNING`), ignores `branch`, and keeps the payload.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `traj-1.agent`. |
| `ev-1` | `{ step }` (`agent`, declares `c1`) | `R6`: Opens Step 1 (`GENERATING`). |
| `ev-2` | `{ branch: { after_event_id: "ev-0" }, action }` (`c1` output) | Emits `consolidation-branch-ignored` (`WARNING`), ignores `branch` (no rewind), chains linearly; `R2`: Attaches `"README.md"` to `c1`, advances Step 1 `end_time` to `10:00:02Z` (`OBSERVED`). |
| `ev-3` | `{ step }` (`agent`, `"Done."`, `completed`) | `R10`: Opens Step 2 (`10:00:03Z`). |

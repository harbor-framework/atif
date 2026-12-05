# `branching-rewind` Derivation Notes

Aligned `traj-rw#rewind-1` with normative Phase 1 step 3 (Appendix A Row 1) so the displaced rewind branch inherits `environments: [{"os": "linux", "cwd": "/repo"}]` from pre-fork `ev-0`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`codex-cli`, `environments: [{os: linux, cwd: /repo}]`) | `R1`: Sets `agent` and `environments` (inherited by `traj-rw#rewind-1`). |
| `ev-1` | `{ step }` (`user`: `"Inspect auth.py."`) | `R3`: Emits Step 1 (`18:00:01Z`). |
| `ev-2` | `{ step }` (`agent`, `resp_1`, `read_file` `call_r1`) | `R6`: Opens Step 2 (`GENERATING`). |
| `ev-3` | `{ action }` (`call_r1` output) | `R2`: Updates `call_r1`, advances Step 2 `end_time` to `18:00:03Z` (`OBSERVED`). |
| `ev-4`, `ev-5` | `{ step }` (`user`) + `{ step }` (`agent`, `resp_bad`) | Displaced at `ev-6` into Delta child `traj-rw#rewind-1` (`parent_step_id: 2`, `parent_steps_excluded: true`, `first_step_id: 3`, steps 3..4, inherits `environments`). |
| `ev-6` | Standalone `{ branch: { after_event_id: "ev-3", reason: "rewind" } }` | Records displaced tip `("ev-5", "rewind")`, resets cursor to `ev-3`, aliases `ev-6 -> ev-3`. |
| `ev-7`, `ev-8` | `{ step }` (`user`) + `{ step }` (`agent`, `resp_2`) | `R4` + `R6`: Trunk Steps 3..4. |
| `ev-9` | `{ trajectory }` (`status: "completed"`) | `R1`: Sets `traj-rw.status = "completed"`; `sess-rw` rolls up all 6 native steps (`3250` input, `75` output, `3` LLM calls). |

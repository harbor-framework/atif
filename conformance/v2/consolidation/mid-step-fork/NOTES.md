# `mid-step-fork` Derivation Notes

Verifies mid-step Delta trimming (`first_step_id: 2`), provenance stamping of re-emitted pre-fork Step 2 (`original_trajectory_id: "traj-1"`), zero leakage of post-fork trunk event `ev-6`, and single-counting of Step 2's pre-fork LLM call in `Session.final_metrics`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`claude-code`) | `R1`: Shared prefix metadata. |
| `ev-1` | `{ step }` (`user`) | `R3`: Shared Step 1 (identical on both paths; dropped in Delta child). |
| `ev-2` | `{ step }` (`agent`, `msg_1`, declares `call_1`, `500/20` tokens) | `R6`: Opens Step 2 (`GENERATING`); fork anchor (`parent_event_id: "ev-2"`, `parent_step_id: 2`). |
| `ev-3` | `{ action }` (`call_1` errored, `exit_code: 1`) | Off-trunk `R2`: Updates `call_1` on `traj-1#rewind-1` Step 2 only. |
| `ev-4` | `{ step }` (`agent`, `msg_branch`, `cancelled`, `600/10` tokens) | Off-trunk `R10`: Native Step 3 on `traj-1#rewind-1`. |
| `ev-5` | Standalone `{ branch: { after_event_id: "ev-2", reason: "rewind" } }` | Displaces `("ev-4", "rewind")`, resets trunk head to `ev-2`. |
| `ev-6` | `{ action }` (`call_1` ok, `exit_code: 0`) | Trunk `R2`: Updates `call_1` on `traj-1` Step 2 (`18:00:06Z`). |
| `ev-7` | `{ step }` (`agent`, `msg_trunk`, `completed`, `600/15` tokens) | Trunk `R10`: Native Step 3 on `traj-1`. `sess-mid` sums 4 native steps (`1700` in, `45` out, `3` LLM calls). |

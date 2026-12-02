# `mid-step-fork-self-contained` Derivation Notes

Self-Contained Mode (`self_contained: true`) counterpart to `mid-step-fork`. Verifies that all steps opened at or before `parent_event_id: "ev-2"` (both unchanged Step 1 and mid-step diverged Step 2) are retained with `original_trajectory_id: "traj-1"` and `original_trajectory_reason: "rewind"`, `parent_steps_excluded: false`, `first_step_id: 1`, and `step_count: 3`, while `Session.final_metrics` counts only native steps (`original_trajectory_id == null`).

| Event | Payload Summary | Phase 1–3 Outcome (`self_contained: true`) |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`claude-code`) | `R1`: Shared prefix metadata. |
| `ev-1` | `{ step }` (`user`) | `R3`: Step 1 on `traj-1` (native) and retained on `traj-1#rewind-1` stamped `original_trajectory_id: "traj-1"`, `original_trajectory_reason: "rewind"`. |
| `ev-2` | `{ step }` (`agent`, `msg_1`, `call_1`, `500/20` tokens) | `R6`: Fork anchor (`parent_step_id: 2`); retained on `traj-1#rewind-1` stamped `original_trajectory_id: "traj-1"`, `original_trajectory_reason: "rewind"`. |
| `ev-3` | `{ action }` (`call_1` errored, `exit_code: 1`) | Off-trunk `R2`: Updates `call_1` on `traj-1#rewind-1` Step 2 only. |
| `ev-4` | `{ step }` (`agent`, `msg_branch`, `cancelled`, `600/10` tokens) | Off-trunk `R10`: Native Step 3 on `traj-1#rewind-1` (`total_steps: 3`, `total_duration_ms: 3000.0`). |
| `ev-5` | Standalone `{ branch: { after_event_id: "ev-2", reason: "rewind" } }` | Displaces `("ev-4", "rewind")`, resets trunk head to `ev-2`. |
| `ev-6`, `ev-7` | Trunk `call_1` ok + Step 3 (`completed`, `600/15` tokens) | `traj-1` Steps 2–3; `sess-mid` sums the 4 native steps (`1700` in, `45` out, `3` LLM calls, identical to Delta Mode). |

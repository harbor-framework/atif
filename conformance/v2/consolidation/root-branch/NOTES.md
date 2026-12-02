# `root-branch` Derivation Notes

Verifies Phase 1 root branching when `event.branch.after_event_id` is omitted (`target = null`).

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0`..`ev-2` | `{ trajectory }` + `user` `"Draft 1"` + `agent` `"Draft reply"` | Displaced at `ev-3` as root-forked child `traj-1#rewind-1` (`fork_event = null`, `parent_trajectory_id: "traj-1"`, `parent_event_id` / `parent_step_id` / `parent_steps_excluded` omitted, all steps native `1..2`). |
| `ev-3` | `{ branch: { reason: "rewind" }, step }` (`user`: `"Fresh start"`) | Resets head to `null`, links `prev["ev-3"] = null`; `R3`: Trunk Step 1. |
| `ev-4` | `{ trajectory }` (`my-agent`) | `R1`: Sets `traj-1.agent` on the new trunk path. |
| `ev-5` | `{ step }` (`agent`: `"Fresh reply"`, `completed`) | `R6`: Trunk Step 2. |

# `root-branch` Derivation Notes

Verifies Phase 1 root branching (`event.branch.after_event_id` omitted, `target = null`) together with off-`prev` `{ trajectory }` metadata accumulation.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`agent: my-agent`, `environments: [{ os: "linux", cwd: "/workspace" }]`) | Accumulates off `prev` into `traj-1`'s trajectory metadata patch; inherited by both trunk `traj-1` and displaced root child `traj-1#rewind-1` without re-emission. |
| `ev-1`..`ev-2` | `user` `"Draft 1"` + `agent` `"Draft reply"` (`stop_reason: "cancelled"`) | Displaced at `ev-3` as root-forked child `traj-1#rewind-1` (`fork_event = null`, `parent_trajectory_id: "traj-1"`, `parent_event_id` / `parent_step_id` / `parent_steps_excluded` omitted, all steps native `1..2`, derived `status: "cancelled"`). |
| `ev-3` | `{ branch: { reason: "rewind" }, step }` (`user`: `"Fresh start"`) | Resets head to `null`, links `prev["ev-3"] = null`; `R3`: Trunk Step 1. |
| `ev-4` | `{ step }` (`agent`: `"Fresh reply"`, `stop_reason: "tools"`) | `R6`: Trunk Step 2. |
| `ev-5` | `{ trajectory }` (`status: "completed"`) | Accumulates off `prev` as trunk-only outcome field: overrides `traj-1.status` to `"completed"` without leaking onto `traj-1#rewind-1`. |

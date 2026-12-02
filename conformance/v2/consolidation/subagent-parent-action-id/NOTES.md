# `subagent-parent-action-id` Derivation Notes

Verifies interleaved multi-trajectory event folding for a delegated subagent (`parent_reason: "subagent"`, fresh context `first_step_id: 1`, `parent_steps_excluded` omitted) whose `parent_step_id: 2` resolves from `parent_action_id: "call_sub_1"`.

| Event | Trajectory | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- | :--- |
| `ev-0`, `ev-1` | `traj-root` | `{ trajectory }` + `user` `"Audit auth."` | Root Step 1. |
| `ev-2` | `traj-root` | `{ step }` (`agent`, `SpawnAgent` `call_sub_1`, `300/20` tokens) | Root Step 2 (`GENERATING`). |
| `sev-0`, `sev-1` | `traj-sub-1` | `{ trajectory }` (`parent_action_id: "call_sub_1"`) + `agent` (`150/10` tokens) | Child trajectory Step 1; Phase 3 resolves `parent_step_id: 2`, `trajectory_depth: 1`. |
| `ev-3` | `traj-root` | `{ action }` (`call_sub_1` output) | `R2`: Updates `call_sub_1` on Root Step 2 (`10:00:05Z`). |
| `ev-4` | `traj-root` | `{ step }` (`agent`: `"Audit passed."`, `350/15` tokens) | `R10`: Root Step 3; `sess-sub` rolls up all 4 native steps (`800` in, `45` out, `3` LLM calls). |

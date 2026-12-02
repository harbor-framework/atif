# `multi-root` Derivation Notes

Pins Appendix A Row 16 deterministic record emission order: `meta`, `session`s in first-appearance order, all root trajectories (+ steps) in first-appearance order (`traj-a`, `traj-b`), then child trajectories (+ steps) in displacement order (`traj-a#retry-1`).

| Event | Trajectory | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- | :--- |
| `a-0`, `a-1` | `traj-a` | `{ trajectory }` + `user` `"Task A"` | First root trajectory Step 1 (`sess-mr` synthesized without explicit `session` event). |
| `a-2` | `traj-a` | `agent` `"A try 1"` (`cancelled`) | Displaced at `a-3` → child `traj-a#retry-1` (emitted after both roots). |
| `a-3` | `traj-a` | `branch` → `a-1`, `agent` `"A done"` | `traj-a` Step 2. |
| `b-0`..`b-2` | `traj-b` | `{ trajectory }` + `user` `"Task B"` + `agent` `"B done"` | Second root trajectory Steps 1..2 (emitted before `traj-a#retry-1`). |

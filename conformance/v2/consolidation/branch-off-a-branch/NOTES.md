# `branch-off-a-branch` Derivation Notes

Verifies multi-level Phase 1 off-trunk extraction when a later rewind (`ev-6` → `ev-1`) displaces an earlier branch (`ev-4`..`ev-5`) whose fork anchor (`ev-2`) now belongs to the first displaced branch (`traj-1#rewind-1`).

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0`, `ev-1` | `{ trajectory }` + `user` `"u1"` | Trunk root + Step 1 (`owner = traj-1`). |
| `ev-2`, `ev-3` | `agent` `"a1"`, `"a2"` | Displaced tip #1 (`("ev-3", "rewind")`); walks back to `ev-1` (`traj-1`), emitting `traj-1#rewind-1` (`first_step_id: 2`, steps 2..3, depth 1). |
| `ev-4`, `ev-5` | `{ branch: { after_event_id: "ev-2", reason: "rewind" }, step }` `"b1"` + `"b2"` | Displaced tip #2 (`("ev-5", "rewind")`); walks back to `ev-2` (owned by `traj-1#rewind-1`!), emitting `traj-1#rewind-1#rewind-1` (`parent_step_id: 2`, `first_step_id: 3`, steps 3..4, depth 2). |
| `ev-6` | `{ branch: { after_event_id: "ev-1", reason: "rewind" }, step }` `"c1"` | Trunk Step 2 (`traj-1` steps 1..2, depth 0). |

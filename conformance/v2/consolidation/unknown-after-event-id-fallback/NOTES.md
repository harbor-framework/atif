# `unknown-after-event-id-fallback` Derivation Notes

Verifies Phase 1 recovery when `event.branch.after_event_id` does not reference an earlier event (or standalone-branch alias) in the same `trajectory_id`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `traj-1.agent`. |
| `ev-1` | `{ step }` (`user`: `"First prompt"`) | `R3`: Step 1 (`head = "ev-1"`). |
| `ev-2` | `{ branch: { after_event_id: "ev-missing", reason: "rewind" }, step }` (`agent`) | Emits `consolidation-unknown-branch-target` (`WARNING`), leaves `head = "ev-1"`, chains linearly (`prev["ev-2"] = "ev-1"`), `R6`: Step 2. Zero phantom branches. |

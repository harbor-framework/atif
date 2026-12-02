# `duplicate-event-id` Derivation Notes

Verifies Phase 1 first-seen-wins deduplication for both `[session_id, event_id]` and `[trajectory_id, event_id]`.

| Line / Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| line 2 `sev-1` | `{ session }` (`title: "Original Title"`) | `R1`: Initializes `sess-dup.title`. |
| line 3 `sev-1` | Duplicate `{ session }` (`title: "Ignored Duplicate Title"`) | Emits `consolidation-duplicate-event-id` (`WARNING`); skipped (first-seen wins). |
| line 4 `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `traj-1.agent`. |
| line 5 `ev-1` | `{ step }` (`user`: `"Hello"`) | `R3`: Step 1. |
| line 6 `ev-1` | Duplicate `{ step }` (`user`: `"Duplicate ignored"`) | Emits `consolidation-duplicate-event-id` (`WARNING`); skipped (first-seen wins). |
| line 7 `ev-2` | `{ step }` (`agent`: `"Hi!"`, `completed`) | `R6`: Step 2. |

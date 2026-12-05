# `invalid-event-payload` Derivation Notes

Verifies Phase 1 envelope/payload checks when malformed event records are fed to consolidation: each invalid event emits `consolidation-invalid-event-payload` (`ERROR`) and is skipped without aborting valid events.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-bad-no-tid` | `{ step }` with omitted `trajectory_id` | Emits `consolidation-invalid-event-payload` (`ERROR`), skipped. |
| `sev-bad-no-sid` | `{ session }` with omitted `session_id` | Emits `consolidation-invalid-event-payload` (`ERROR`), skipped. |
| `ev-bad-empty` | `trajectory_id: "traj-1"` with zero payload keys and no `branch` (`ATIF-v2.0`) | Emits `consolidation-invalid-event-payload` (`ERROR`), skipped. |
| `ev-0`, `ev-1` | Valid `{ trajectory }` (`my-agent`) + `{ step }` (`user`: `"valid turn"`) | Consolidated cleanly into `traj-1` Step 1. |

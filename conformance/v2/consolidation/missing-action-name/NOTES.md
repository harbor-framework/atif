# `missing-action-name` Derivation Notes

Pins Appendix A Row 12: `ActionEvent` requires only `action_id`, so a valid stream containing an output-only action (`orphan_1`) without a prior declaration never supplies `action.name`. Consolidation emits `consolidation-missing-action-name` (`ERROR`) and omits `name` without fabricating a placeholder or `"name": null`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `traj-1.agent`. |
| `ev-1` | Standalone `{ action }` (`action_id: "orphan_1"`, `output: ["raw output"]`, no `name`) | `R6`: Opens Step 1, synthesizes `action` part, sets `end_time = 10:00:01Z`, emits `consolidation-missing-action-name` (`ERROR`), omits `action.name`. |

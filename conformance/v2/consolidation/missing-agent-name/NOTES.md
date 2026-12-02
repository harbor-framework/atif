# `missing-agent-name` Derivation Notes

Pins Appendix A Row 12: valid `events` streams may omit `agent` entirely (`traj-no-agent`) or emit a partial `AgentMetadataPatch` without `name` (`traj-partial-agent`). Consolidation emits `consolidation-missing-agent-name` (`ERROR`) and serializes faithfully without inventing a name or emitting `"name": null`.

| Event | Trajectory | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- | :--- |
| `ev-1` | `traj-no-agent` | `{ step }` (`user`) | Step 1; no `agent` patch ever received → emits `consolidation-missing-agent-name` (`ERROR`), omits `trajectory.agent`. |
| `ev-2` | `traj-partial-agent` | `{ trajectory }` (`agent: { model: { name: "gpt-5" } }`) | `R1`: Records `agent.model` with no `agent.name`. |
| `ev-3` | `traj-partial-agent` | `{ step }` (`agent`, `completed`) | Step 1; emits `consolidation-missing-agent-name` (`ERROR`), keeps `agent: {"model": {"name": "gpt-5"}}` with no `name` key. |

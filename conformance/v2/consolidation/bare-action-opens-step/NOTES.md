# `bare-action-opens-step` Derivation Notes

Verifies `R6` opening a `source: "agent"` step from a standalone `{ action }` declaration, synthesizing `{ "type": "action", "action_id": "a1" }` in `Step.content[]`, and pinning Appendix A Row 9 (`total_llm_calls: 1` across 2 steps because Step 1 has no `metrics`, no non-action model content, and no `stop_reason`).

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`) | `R1`: Sets `agent`. |
| `ev-1` | Standalone `{ action }` (`a1`, `init_workspace`) | `R6`: Opens Step 1 (`source: "agent"`), synthesizes `{"type":"action","action_id":"a1"}`, indexes `a1` (`GENERATING`). |
| `ev-2` | `{ action }` (`a1` output, `exit_code: 0`) | `R2`: Updates `a1` in place, sets `end_time = 10:00:02Z` (`OBSERVED`). |
| `ev-3` | `{ step }` (`agent`: `"Workspace ready."`, `completed`, `100/10` tokens) | `R10`: Opens Step 2; `final_metrics.total_steps = 2`, `total_llm_calls = 1`. |

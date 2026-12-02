# `paired-example-no-metrics-response-id` Derivation Notes

Matches the intro Paired Example in `spec/v2.0/SPEC.md` (with full Phase 3 `meta.manifest`, `ancestor_trajectory_ids: []`, and `trajectory_depth: 0` populated). Pins Appendix A Row 4: `event.response_id` (`"msg_1"`, `"msg_2"`) does **not** fabricate an empty `Step.metrics` object when no metrics payload arrived.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`my-agent`, `claude-sonnet-4-5`) | `R1`: Sets `traj-1.agent`. |
| `ev-1` | `{ step }` (`user`) | `R3`: Step 1 (`18:00:01Z`). |
| `ev-2` | `{ step }` (`agent`, `response_id: "msg_1"`, `call_1` & `call_2`, no `metrics`) | `R6`: Opens Step 2 (`GENERATING`); no `metrics` fabricated. |
| `ev-3` | `{ action }` (`call_2` output, `exit_code: 0`, no `end_time`) | `R2`: Merges into `call_2`, sets `call_2.end_time = 18:00:03Z` from `event.timestamp`, advances Step 2 `end_time` (`OBSERVED`). |
| `ev-4` | `{ action }` (`call_1` output, `exit_code: 0`, no `end_time`) | `R2`: Merges into `call_1`, sets `call_1.end_time = 18:00:04Z`, advances Step 2 `end_time` to `18:00:04Z`. |
| `ev-5` | `{ step }` (`agent`, `response_id: "msg_2"`, `completed`, no `metrics`) | `R10`: Opens Step 3 (`18:00:05Z`); no `metrics` fabricated; `traj-1.status` derived as `"completed"`, `final_metrics` omitted. |

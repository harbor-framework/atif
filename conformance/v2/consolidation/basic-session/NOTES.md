# `basic-session` Derivation Notes

Adapted from the informative reference example in `spec/v2.0/examples/session.{atif-e,atif}.jsonl` (immutable) with three normative alignments logged under **Known Spec Errata** in `conformance/README.md`:

1. Added the pass-through `com.example.annotation` `extension` record to `input.atif-e.jsonl` (present in output, omitted from the immutable spec example input).
2. Set `ancestor_trajectory_ids: []` on root `traj-1` (Appendix A Row 2).
3. Retained inherited `environments: [{"os": "linux", "cwd": "/workspace"}]` on displaced branch `traj-1#retry-1` (Appendix A Row 1).

| Line / Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`agent: claude-code`, `environments: [{os: linux, cwd: /workspace}]`) | `R1`: Populates `traj-1.agent` and `traj-1.environments` (inherited by `traj-1#retry-1`). |
| `ev-1` | `{ step }` (`source: "user"`) | `R3`: Emits `traj-1` Step 1 (`start_time = end_time = 18:00:01Z`). |
| `ev-2` | `{ step }` (`response_id: "msg_01"`, reasoning, `output_tokens: 0`) | `R6`: Opens `traj-1` Step 2 (`GENERATING`). |
| `ev-3` | `{ step }` (`response_id: "msg_01"`, text + `Bash` `toolu_01`, `output_tokens: 45`, `cost_usd: 0.0015`) | `R7`: Coalesces into Step 2, snapshot-replaces `metrics`, registers `toolu_01`. |
| `ev-4` | `{ action }` (`action_id: "toolu_01"`, output + `exit_code: 0`) | `R2`: Updates `toolu_01` in place, advances Step 2 `end_time` to `18:00:04Z` (`OBSERVED`). |
| `ev-5` | `{ step }` (`response_id: "msg_bad"`, `stop_reason: "cancelled"`, unpriced metrics) | Off-trunk: Extracted into Delta child `traj-1#retry-1` (`parent_step_id: 2`, `parent_steps_excluded: true`, `first_step_id: 3`, `status: "cancelled"`, inherits `agent` and `environments`). |
| `ev-6` | `{ branch: { after_event_id: "ev-4" }, step }` (`response_id: "msg_02"`, `completed`, `cost_usd: 0.0008`) | Displaces `ev-5`; `R10`: Opens `traj-1` Step 3. |
| `ev-7` | `{ trajectory }` (`status: "completed"`) | `R1`: Sets `traj-1.status = "completed"` (post-fork, so never leaks to `traj-1#retry-1`). |
| line 10 | `extension` (`com.example.annotation`) | Passed through intact at EOF; `sess-1.final_metrics` omits `total_cost_usd` (only 2 of 3 metric-bearing native steps are priced). |

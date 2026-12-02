# `parallel-tools-out-of-order` Derivation Notes

Verifies out-of-order parallel `R2` tool result correlation (`toolu_grep_2` returning before `toolu_read_1`) combined with `R7` `response_id` coalescing and verbatim fractional-second timestamp selection (`.500Z`, Appendix A Row 15) with zero phantom branches.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`claude-code`, `claude-sonnet-4-5`) | `R1`: Sets `traj-par.agent`. |
| `ev-1` | `{ step }` (`user`: `"Check auth.py and search for TODOs."`) | `R3`: Step 1 (`12:00:01Z`). |
| `ev-2` | `{ step }` (`agent`, `msg_par`, reasoning + `toolu_read_1`, `800/20` tokens) | `R6`: Opens Step 2 (`GENERATING`, `start_time: 12:00:02Z`). |
| `ev-3` | `{ step }` (`agent`, `msg_par`, `toolu_grep_2`, `stop_reason: "tools"`, `800/40` tokens) | `R5`/`R7`: Coalesces into Step 2, snapshot-replaces `metrics`, advances `end_time` to `12:00:02.200Z`. |
| `ev-4` | `{ action }` (`toolu_grep_2` output, `end_time: 12:00:03Z`) | `R2`: Updates `toolu_grep_2` in place, advances Step 2 `end_time` to `12:00:03Z` (`OBSERVED`). |
| `ev-5` | `{ action }` (`toolu_read_1` output, `end_time: 12:00:04.500Z`) | `R2`: Updates `toolu_read_1` in place, advances Step 2 `end_time` to `12:00:04.500Z` verbatim. |
| `ev-6` | `{ step }` (`agent`, `msg_final`, `completed`, `1050/18` tokens) | `R10`: Opens Step 3 (`12:00:05Z`). |
| `ev-7` | `{ trajectory }` (`status: "completed"`) | `R1` + Phase 3: Sets `status: "completed"`, rolls up `1850` in, `58` out, `total_duration_ms: 4000.0`. |

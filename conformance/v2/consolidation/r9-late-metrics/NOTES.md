# `r9-late-metrics` Derivation Notes

Verifies all three `R9` behaviors: no-op when no `agent` step exists (`ev-2`), attaching late `metrics` + `stop_reason` in `OBSERVED` without leaving `OBSERVED` (`ev-5`, inheriting `response_id: "msg_1"` from Step 2), and attaching late `metrics` in `IDLE` after a `user` turn to the most recent `agent` step (`ev-8` → Step 3).

| Event | State | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- | :--- |
| `ev-0` | `IDLE` | `{ trajectory }` (`my-agent`) | `R1`: Sets `agent`. |
| `ev-1` | `IDLE` | `{ step }` (`user`: `"Hi"`) | `R3`: Step 1 (`IDLE`). |
| `ev-2` | `IDLE` | `{ step }` (`agent`, `metrics` only) | `R9`: No prior `agent` step exists → no-op (`IDLE`). |
| `ev-3` | `IDLE` | `{ step }` (`agent`, `response_id: "msg_1"`, declares `c1`) | `R6`: Opens Step 2 (`GENERATING`). |
| `ev-4` | `GENERATING` | `{ action }` (`c1` output) | `R2`: Updates `c1` (`OBSERVED`). |
| `ev-5` | `OBSERVED` | `{ step }` (`agent`, `stop_reason: "tools"` + `metrics` only) | `R9`: Attaches to Step 2 (filling `metrics.response_id = "msg_1"`), advances `end_time` to `10:00:05Z`, stays `OBSERVED`. |
| `ev-6` | `OBSERVED` | `{ step }` (`agent`: `"All done."`, `completed`) | `R10`: Opens Step 3 (`GENERATING`). |
| `ev-7` | `GENERATING` | `{ step }` (`user`: `"Thanks"`) | `R4`: Closes Step 3, appends Step 4 (`IDLE`). |
| `ev-8` | `IDLE` | `{ step }` (`agent`, `metrics` only) | `R9`: Attaches to most recent `agent` step (Step 3), advances Step 3 `end_time` to `10:00:08Z`. |

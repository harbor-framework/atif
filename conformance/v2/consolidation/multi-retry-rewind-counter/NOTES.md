# `multi-retry-rewind-counter` Derivation Notes

Verifies multiple displaced branches from the same parent fork anchor receive distinct unique `trajectory_id` values and infer `parent_reason: "retry"` (single replaced `agent` step) vs `"rewind"` (starts with `user` or spans multiple steps) when `branch.reason` is omitted. Consolidators may choose any unique generated branch IDs (matched up to α-equivalence by the Semantic Conformance Comparator).

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0`, `ev-1` | `{ trajectory }` + `user` `"Solve x"` | Trunk Step 1 (`parent_step_id: 1` for all three children). |
| `ev-2` | `agent` `"bad try 1"` (`cancelled`) | Displaced tip #1 (single `agent` step) → inferred `parent_reason: "retry"` (e.g., `traj-1#retry-1`). |
| `ev-3` | `branch` → `ev-1`, `agent` `"bad try 2"` (`cancelled`) | Displaced tip #2 (single `agent` step) → inferred `parent_reason: "retry"` (e.g., `traj-1#retry-2`). |
| `ev-4`, `ev-5` | `branch` → `ev-1`, `user` `"wrong turn"` + `agent` `"wrong answer"` | Displaced tip #3 (2 steps starting with `user`) → inferred `parent_reason: "rewind"` (e.g., `traj-1#rewind-1`). |
| `ev-6` | `branch` → `ev-1`, `agent` `"final answer"` (`completed`) | Trunk Step 2. |

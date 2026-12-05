# `multi-env-and-metrics` Derivation Notes

Verifies keyed `environments[]` upsert by `name` (nested `VcsInfo` sub-struct merge), explicit `[]` clear-patches (`tags: []`, `agent.skills: []` omitted when empty per Appendix A Row 11), and Phase 3 rollups combining `Step.metrics` with `Action.metrics`.

| Event | Payload Summary | Phase 1–3 Outcome |
| :--- | :--- | :--- |
| `ev-0` | `{ trajectory }` (`skills: [lint]`, `environments: [dev, stage]`, `tags: [draft, temp]`) | `R1`: Initializes agent catalog, named environments, and tags. |
| `ev-1` | `{ trajectory }` (`skills: []`, `environments: [{name: "dev", vcs: {dirty: true}}]`, `tags: []`) | `R1`: Clears `skills` and `tags` (omitted from wire output); upserts `dev` in place while preserving `os`, `cwd`, `vcs.system`, `vcs.branch`, and `stage`. |
| `ev-2` | `{ step }` (`agent`, `r1`, `1000/100`, `$0.002`) + `act-1` (`200/50`, `$0.001`) | `R6`: Step 1; `final_metrics` sums both (`1200` in, `150` out, `total_cost_usd: 0.003`, uniform `cost_source: "reported"`, `total_llm_calls: 2`, 2 granular buckets). |

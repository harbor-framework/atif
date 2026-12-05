# `late-action-on-displaced-branch`

Exercises Phase 1 routing of late `{ action }` events for actions declared on a displaced branch:

- `ev-2` declares `call_slow`, then `ev-3` rewinds after `ev-1`, displacing `ev-2` onto `traj-1#retry-1`.
- `ev-4` emits the late `{ action }` result for `call_slow` with structured `error` (`ErrorInfo`) and omitted `errored`.
- Phase 1 routes `ev-4` onto `traj-1#retry-1`'s tip without moving trunk `head`, so `traj-1` stays cleanly at 2 steps while `traj-1#retry-1`'s `call_slow` receives `output`, `end_time`, `error`, and implied sticky `errored: true`.

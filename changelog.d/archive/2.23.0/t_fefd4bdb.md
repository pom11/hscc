kind: Fixed
task: t_fefd4bdb

- **`env_republish` fault stamps carry state.** The fault stamp used to drop the
  baseline, so one tick with an unreadable `facts.json` — exactly what a re-sync mid-rewrite
  produces — re-baselined the stream and the next selection move was silent (A->B alerts,
  unreadable tick, B->C: no alert). Fault stamps now carry `env`, `stamp`,
  `alerted_transition` and `alerted_ts` through, so a move landing during a fault window
  still alerts against the last known env.

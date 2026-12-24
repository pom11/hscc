kind: Fixed
task: t_2f2bb80e

- **Engine-wedge recovery streaks count fresh probe detections, not
  recovery ticks.** `recover_engine_wedge()` re-read the latest
  `engine_wedge` stream every 60 s recovery-loop tick and incremented
  `wedge_streak` for every wedged unit without ever comparing the
  stream's `last_check` stamp against the last consumed one — one
  frozen verdict (a probe that failed to publish a fresh stream) was
  counted once per recovery tick and could fire a container stop off a
  single detection, against the module's own `N consecutive checks`
  law (AUDIT t_c8abf13d F1). Consumption is now stamp-gated: each
  unit's record remembers the last stamp consumed for it and only a
  newer stamp may advance or reset a streak; a stream with no stamp
  cannot be deduped and stays fresh, so a missing stamp never silently
  blocks recovery.

kind: Fixed

- **The render harness pins `now` to the fixture's own sample instant, so no
  frame in a batch renders stale-dimmed.** Every arm used to compute staleness
  against the wall clock while drawing a committed fixture, so the morning after
  a fixture set landed, all 75 iOS frames carried `stale · <fixture ts>` at half
  opacity — and a dimmed frame is not a colour sample, so every colour score of
  that batch read wrong at once. The clock is now a value the ENTRY carries
  (`StaleState.now`, defaulting to the real clock, which is what every shipped
  provider passes) and the harness injects the fixture's
  `monitor.json json.timestamp` — read from the fixture, never restated as a
  literal, so a fixture bump moves the pin with it. One pin per process feeds
  both legs of the macOS run. Before any PNG is written the harness prints the
  pin and asks each of the five shipped entries its own staleness verdict, and
  a single `stale ·`/`offline ·` label fails the run by name: 75 silently
  dimmed frames still print `PASSED`, which is how this went unnoticed.
  Production behaviour is unchanged — the views still age live data against the
  real clock, so a device that stopped refreshing still goes stale.

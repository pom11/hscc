# render_harness fixtures — ONE sample instant

These files are one fleet sample, so they name ONE instant and say so
consistently. Not one file may carry a stamp that another contradicts.

**The sample is 2026-12-06T09:12:04Z** (`1796548324.221337`), and
`monitor.json`'s top-level `json.timestamp` IS that instant: the harness
DERIVES its pinned clock from that one field (`harnessNow(fixturesDir:)`), so
it is the value everything else must sit at or behind.

Rule when you add or bump a stamp:

- Nothing may be stamped AFTER `monitor.json json.timestamp`. An age measured
  backwards is not negative on screen — `StaleState.ageMinutes` is
  `max(0, …)`, so it reads `0 min`, i.e. "just now", for data that is not.
- Nothing may be stamped so FAR before it that the surface goes stale in the
  frame: each kind stale-flags past `2 x refreshMinutes`
  (cluster 30, the other four 15 ⇒ 60 / 30 min).
- Stamps inside one payload must agree with each other. `rows[].age_s` and
  `rows[].enqueued_at` are the same fact for a live row
  (`hscc-api/docs/WIDGET_ROUTES.md`: "seconds since enqueue for live rows"),
  so they must differ by exactly the payload's own `generated_at`.

Why the rule is enforced by a gate and not by care: a batch with a stamp past
the pin printed `age=0min` on all five surfaces, no `stale ·` label, and
`RENDER HARNESS PASSED` — while every one of its durations read `0s` for a
card started 11 hours earlier. `assertPinnedClock` fails that by name now.

The history window moves as ONE delta with the rest (its 60 s step, 1 h
length and which buckets carry points are geometry, not clock: only the
absolute base shifts, so no chart moves).

`history.json` carries BOTH series the widgets read. `hosts[]` feeds the
macOS dropdown's four host panels; the large cluster tile's 2 h
total-throughput chart is an ENGINE series (`ClusterThroughput.series`
sums `gen_tps` from `engines[]`, keyed `node:port`), so it needs engine
rows — a `gen_tps` value on a host row is never read. The four engine rows
per timestamp mirror `monitor.json serving`: same identity, model and
`gen_tps` at the window's last point, so the chart's right-hand edge
(116.5 tok/s) equals the headline the same tile prints. `counts` counts
identities, not rows — a stylisation the shipped `speak` line shares; the
live route counts points.

`kanban_blocked.json` is cards-running's SECOND read
(`GET /v1/kanban/blocked`, byte-identical to the same payload committed for
`model_decode_check`). It carries no absolute stamps at all — its rows age
by `age_days`, a relative fact the route computes — so it cannot disagree
with the sample instant, and the harness may feed it to the projection
without a clock claim. Before it, the harness passed `blocked: nil` and
every cards-running frame drew the blocked row as em: honest, but no pixel
proof of the surface's own second read.

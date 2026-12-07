kind: Fixed
task: t_f10a4ab2

- **`ios-app/scripts/render_harness/fixtures/` — the fixture set now names ONE
  sample instant, so no surface ages backwards.** `monitor.json`'s numeric
  `json.timestamp` said 2026-12-05 19:46:40Z while the four sample stamps
  inside that same payload, `mobile_summary.generated_at` and
  `merge_queue.generated_at` said 2026-12-06 09:12:04Z — 13 h 25 m later. The
  render harness derives its pinned clock from that numeric field
  (t_b77aabd9), so it was pinning "now" 13 hours behind its own data: two
  surfaces were aged BACKWARDS — `dataAt` after `now`, clamped to `0 min` by
  `StaleState.ageMinutes`' `max(0, …)` — and three more drew every card
  duration as `0s`, including a "Longest running 0s" headline over a task
  started 11 h earlier. None of it was stale-flagged, so the 0-of-5 guard
  printed `PASSED` over the whole batch. The ISO stamps are the honest ones,
  so the numeric one moves to meet them (sub-second fraction kept, so the
  route's assembly stamp stays a hair after the samples it assembled), and
  `history.json`'s window moves by one delta with them — a sample taken at
  09:12:04Z cannot answer a 1 h window that closed 14 h earlier.
  `merge_queue.json`'s third row had the same disease at row level: `age_s: 96`
  against an `enqueued_at` 456 s before its own `generated_at`, which the
  route defines as one fact ("seconds since enqueue for live rows"), so the
  two now agree.
---
kind: Verified
task: t_f10a4ab2

- **`ios-app/scripts/render_harness/harness.swift` — the pinned-clock guard
  now refuses a stamp past the pin, the one fixture defect that used to pass.**
  A surface stamped after the pin prints `age=0min` with no label at all: the
  clamp swallows the sign, so the batch looked fresh, printed
  `stale-flagged surfaces: 0 of 5` and wrote 75 frames of `0s` durations.
  `assertPinnedClock` now compares each entry's own `dataAt` against its own
  `now` and fails the run naming the surfaces and how far ahead of the pin
  each is. Equality is honest — cluster, cards-running and needs-me take the
  pin AS their `dataAt` by construction — so only a stamp strictly after it is
  a defect. Proven non-vacuous by pointing the harness at the
  pre-fix fixtures: `FAIL: 2 of 5 surfaces are stamped AFTER the pinned clock
  and age backwards into the clamp` — kanban-monitor 803 min ahead of the pin,
  merge-queue 798 min ahead — against
  `age=0/0/2/0/7min … RENDER HARNESS PASSED` on the fixed set (both arms,
  75 iOS + 100 macOS frames + 5 popovers, 0 of 5 stale-flagged).

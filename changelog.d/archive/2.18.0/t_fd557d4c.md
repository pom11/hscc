kind: Added
task: t_fd557d4c

* CI: the `apple` compile job (app-build-checks) and the `leg` matrix job
  (pytest-legs) now carry explicit timeout budgets — 45 and 30 minutes,
  measured from 2026-12-08 pass distributions (apple n=20, 7m07s..25m20s;
  slowest passing leg 11m22s) instead of the 6 h an unset timeout bills.
  A hung build now dies at a budget real passes clear; each value is
  pinned by a workflow test with the measured floor.
---
kind: Verified
task: t_fd557d4c

* Duration sweep over every completed app-build-checks and pytest-legs run
  of 2026-12-08: the four macos jobs killed that day were NOT timeout
  kills — all read conclusion=cancelled with needs-result `abandoned`
  (GitHub's hosted-runner-loss state), one of them a concurrency supersede
  from a second push to main ten minutes after the first. Three of the
  20 apple passes completed beyond 15 min (19m55s, 24m31s, 25m20s),
  which no 15-minute default could survive; the 15-minute story is
  pool-infra queueing, and the timeout knob is hang hygiene only.

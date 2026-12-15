kind: Fixed
task: t_fa5c6ab5

- **`hscc project new --apply` now prints the operator checklist.** The
  measured W2 e2e (t_3f1d6772) run log ended at "project 'w2probe' created."
  — no mention of tmux/pane/layout/fleet-check/cron anywhere. The success
  panel now names the operator-only steps under `next steps:`: open a tmux
  pane for `<name>-orch` (`hscc project chat <name>`), add the board to the
  fleet-check cron's board list, and (W2-3, t_ff726563 — verbatim the PR
  1007 lines, so whichever lands first subsumes the other)
  `hscc merge-queue enable <name>`.
- **A never-paned fresh `<board>-orch` now backs off instead of retrying
  forever.** Complementing the print: `make_paneless_checker(repl=no panes)`
  had returned `None` for a freshly created profile — the never-paned new
  orch was NOT skipped, it stayed on the retry path. That is how the
  orchpad→orchpad-orch ~2200-failed-wake loop was BORN (t_a5970748):
  `project new` creates board + profile by convention, pane-liveness is an
  undocumented manual step, and the waker retries until someone opens a
  pane. The waker now recognizes the third, transient evidence — zero
  panes AND a profile directory created inside `fresh_grace_s` (default
  86400; 0 disables) — records `fresh-orch-grace` in its state, and DEFERS:
  the batch is kept pending (a drain would drop wakes that become
  deliverable once the operator opens the pane), nothing is attempted, no
  audit line, no wake claim, one log line per backoff window. Bounded by
  construction: a pane appearing, or the directory ageing past the window,
  hands the board back to the normal retry/backoff path.


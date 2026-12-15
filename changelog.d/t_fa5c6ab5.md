kind: Fixed
task: t_fa5c6ab5

- **A never-paned fresh `<board>-orch` now backs off instead of retrying
  forever.** `hscc project new` creates the board and the `<name>-orch`
  profile but no pane, and the waker's paneless gate — by design — kept such
  a board on the retry path (a never-paned new orch is not a retired
  identity). Measured (W2 e2e, t_3f1d6772, probe `waker_mapping`):
  `make_paneless_checker(repl=no panes)(board, '<board>-orch')` returned
  `None` for the fresh profile — the exact shape the orchpad→orchpad-orch
  ~2200-failed-wake loop was BORN from (t_a5970748). The waker now recognizes
  the third, transient evidence — zero panes AND a profile directory created
  inside `fresh_grace_s` (default 86400; 0 disables) — records
  `fresh-orch-grace` in its state, and DEFERS: the batch is kept pending
  (a drain would drop wakes that become deliverable once the operator opens
  the pane), nothing is attempted, no audit line, no wake claim, one log
  line per backoff window. Bounded by construction: a pane appearing or the
  directory ageing past the window hands the board back to the normal
  retry/backoff path.

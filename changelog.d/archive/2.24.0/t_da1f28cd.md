kind: Changed
task: t_da1f28cd

* The 12-row full check (`scripts/release_check.py`) gates 2.24.0 as the
  design wrote it: **all twelve rows are release blockers**, no longer just
  2,3,4,5,6,9,11. The five formerly report-only rows were fixed so each can
  gate honestly — row 1 checks the tree file where the design puts it (next
  to the registry; the old `.hscc/` path could only be vacuously green),
  row 7 passes the artifact root where the shipped call passed a context
  object and now demands the named `one-writer lock NOT active` lines from
  `hscc doctor` and `project tree`, row 8 drives the shipped
  `hscc project sync-hermes` verb twice against a fabricated store and
  enforces the acceptance laws on the store bytes (no duplicates, no board
  ever set, foreign projects identity-kept, second pass writes nothing),
  row 10 proves "old version works" by RUNNING the old console script after
  the rollback, and row 12 now IS the acceptance list — six named items
  mapped to their lane files, executed on the artifact inside a sealed
  throwaway home, where a missing lane file is a FAIL and a skipped item is
  not green. `--gate` defaults to 2.24.0; the weekly/dispatch CI matrix
  (macOS + ubuntu) needs no flag change — the script's exit code remains
  the whole policy.

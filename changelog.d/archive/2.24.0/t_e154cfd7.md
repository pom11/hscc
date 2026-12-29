kind: Fixed
task: t_e154cfd7

* The bootstrap patch stage now renders the apply, not its exit code:
  a zero-apply run reports `already applied (skipped)` instead of
  `applied`, a documented-empty set (the sparkrun dir now ships its
  tracked marker) is a named no-op, and a fresh carrier apply names
  that the RUNNING gateway is not reloaded yet — the reload verb
  rides the same line. An absent optional `sparkrun` checkout is a
  skip in the fleet-wide `--check`, never a structural red (BD-1..BD-5).
* The `hermes runtime pin` doctor row matches a release TAG with
  `git describe --tags HEAD` instead of a string prefix over
  `git log`, so a longer tag that merely starts with the pinned string
  no longer fakes a green pin (BD-4).

kind: Fixed
task: t_fbc974c4

- **A dispatch from a cap-less profile could fan out past the host.**
  Carrier patch 0018 makes hermes' `resolve_dispatch_caps` fall back to the
  ROOT home's declared `kanban` caps when the profile home declares none
  (home values always win, incl. `max_spawn: 0`; unreadable root = today's
  behavior, fail-safe per 0009's law). Defense-in-depth behind
  #1107 (`ensure_kanban_caps_everywhere` + the `doctor_kanban_caps` row)
  for the 2026-12-25 overload entry. Ships the literal gate:
  `hscc-bootstrap/tests/test_kanban_caps_dispatch_gate.py` drives a REAL
  hermes tree (5 ready cards, both caps at 2, `dry_run=True`) — arm A
  proves never-more-than-cap spawns, arm B pins
  `skipped_per_profile_capped` carrying the excess 3.

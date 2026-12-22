kind: Fixed
task: t_5fb4db31

* `hscc doctor` is a real verb: it locates `doctor.py` through the same
  bootstrap-dir resolver as `hscc bootstrap` and spawns it under the Hermes
  venv python resolved via `hscc_daemon.hermes_python` — never a PATH
  python3, never a hardcoded path. Under any other interpreter the two
  kanban rows read hermes' kanban lib through `autodown.board_db_paths`,
  the import fails, the seam fails closed, and the rows print UNCHECKED —
  an invocation artifact, not fleet state. The verb refuses to run (rc 1,
  naming where it looked) rather than fall back and dress that up as a
  green report. `-h`/`--help` intercept before any spawn.

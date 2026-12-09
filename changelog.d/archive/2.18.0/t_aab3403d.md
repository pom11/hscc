kind: Fixed
task: t_aab3403d

- **`hscc_daemon/health.py` — the gentle worker relaunch no longer hands
  `--ensure` to a running job, and its detached client is finally counted.**
  The keep-alive supervision in `check_workers` relaunched a down unit with
  `sparkrun run --ensure` detached and fire-and-forget — even when the
  `sparkrun status` sweep still reported the unit's job as running (the case
  whenever the preceding `sparkrun stop` failed or raced; its failure is only
  logged `WARN ... relaunching anyway`). That call is not a no-op: it prints
  `Job already running` and then blocks in a readiness observation that needs
  a fresh first inference token from a launch that already happened —
  unsatisfiable by construction, 3944 s observed, three such blocks appended
  to ONE `~/.hscc/relaunch-<node>-<port>.log` because every later tick piled
  up another identical, untracked client. This is the daemon half of the
  #852 incident class; the apply half was cut off there, this path now
  adopts the same doctrine: the sweep verdict
  (`_sweep_reports_unit_running`, the sanctioned structured status read) is
  the skip authority BEFORE anything is stopped or launched — a live job at
  the unit's exact host:port issues NOTHING, keeps the unit truthfully
  counted `down`, surfaces as `deferred_running` in the workers stream, and
  accrues toward the debounce auto-heal, the only verb that can repair a
  running-but-hollow container (it stops first and runs WITHOUT `--ensure`).
  An unverifiable sweep (`NO_STATUS`, or this host's own error entry) reads
  as None and proceeds — this path's fail-open house style. Second guard:
  the detached client's handle is now tracked per `(node, port)`; while
  `poll()` says it is alive, a second relaunch for the same unit issues
  nothing — not even the stop — and `poll()` doubles as the zombie reaper,
  so a dead client never wedges supervision. Rejected alternative: a
  bounded non-detached `run_cmd(timeout=SPARKRUN_LAUNCH_WAIT_TIMEOUT)` —
  the detach exists because weight staging runs 5–10+ min, so any bound
  short of that kills legitimate loads and a bound long enough never to
  fire is no bound; the hang is prevented at its source instead of timed.
  Tests: `TestGentleRelaunchGuards` + `TestSweepReportsUnitRunning`
  (fakes only, no fleet command); the new module dict is rebound per-test
  in the daemon conftest after it caught an order-dependency in
  `TestWorkersStartupGrace`.

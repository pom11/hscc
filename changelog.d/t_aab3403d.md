# daemon: the gentle worker relaunch no longer hands `--ensure` to a running job

The keep-alive supervision in `check_workers` relaunched a down unit with
`sparkrun run --ensure` detached and fire-and-forget — even when the
`sparkrun status` sweep still reported the unit's job as running (the case
whenever the preceding `sparkrun stop` failed or raced; its failure is only
logged `WARN ... relaunching anyway`). That call is not a no-op: it prints
`Job already running` and then blocks in a readiness observation that needs a
fresh first inference token from a launch that already happened —
unsatisfiable by construction, observed at 3944 s in
`~/.hscc/relaunch-<node>-<port>.log`. And because the detached client was
never tracked, every later tick that fell outside the load-grace window could
pile up another identical client against the same running job.

Now the gentle path adopts the skip doctrine `hscc cluster apply` gained
(#852): the sweep verdict is the authority BEFORE anything is stopped or
launched. If sparkrun reports a live job on the unit's host:port, the daemon
launches nothing — it logs the deferral naming the reason, leaves the unit
counted `down` (true), and surfaces it in the workers state as
`deferred_running`. The debounce auto-heal, which stops first and runs WITHOUT
`--ensure`, remains the only verb that can repair a running-but-hollow
container.

Also: the detached relaunch client's process is now tracked per (node, port).
While one is still alive, a second relaunch for the same unit issues
nothing — not even the stop. A dead client is reaped (via `poll()`, which is
also the zombie reaper) and the next tick may launch again.

Rejected alternative: replacing the detached launch with a bounded
`run_cmd(timeout=SPARKRUN_LAUNCH_WAIT_TIMEOUT)` — the detach exists because
weight staging runs 5–10+ min, so any bound short of that kills legitimate
loads, and a bound long enough to never fire is no bound at all. The client
hang is now prevented at its source instead of being timed.

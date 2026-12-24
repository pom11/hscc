kind: Fixed
task: t_c55dd0fd

* detached-proxy-replay verification now proves PID identity, not port
  presence: an untracked foreign listener on :4000 no longer resolves the
  replay VERIFIED, clears the durable failed-replay streak, or writes
  restart_state verified (AUDIT-proxy-watchdog F1/F2 — both the inline
  replay and the in-flight observation branch consult the same
  tri-state ancestry walk every other identity verdict uses)
* a handled SCOPED drift-repair tick no longer inflates the global
  relaunch_streak — a dead-backend unit recreate is neither a relaunch
  attempt nor a failure, and must not arm the replay cap for a fault
  that never failed (AUDIT-proxy-watchdog F3)
* the proxy_watchdog verify row's next_step names
  ~/.hscc/state/proxy-replay.log, where the replay log actually is,
  instead of the nonexistent ~/.hscc/logs/ path (AUDIT-proxy-watchdog F4)

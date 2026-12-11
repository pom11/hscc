kind: Fixed
task: t_8fb1bfad

- **A heal lease whose holder pid was dead on this host blocked every
  repair path for the full TTL.** Measured during the .246 incident
  (2026-12-11 16:1x): the daemon died mid-repair, `heal-lease.json`
  survived, and the restarted daemon honoured the dead pid until
  `HEAL_LEASE_TTL_S` elapsed. `read_lease` now validates the record:
  a locally-provable-dead holder (`os.kill` ESRCH) is broken on read —
  unlink plus a WARN naming pid/who/subject — so `held_by`, `acquire`
  and `renew` never wait a TTL for a process that no longer exists.
  Anything unverifiable is still honoured — live pids (incl. EPERM),
  pid-less legacy records, and records whose new `host` field names a
  different machine, since pids are host-scoped and cannot be probed
  remotely. `acquire` records `host` alongside `pid` going forward.

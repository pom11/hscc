kind: Fixed
task: t_f4e7fb4a

- **A busy cluster now gets a gateway restart anyway: the drain waits for
  a quiet moment instead of failing forever.** The `gateway_leak` guard
  used to hold only the cards that were READY the moment the breach
  fired, wait its grace, and refuse while workers still ran — but the
  dispatcher kept starting cards that became ready during the wait, so
  over a busy fleet the running-count never fell, the restart never
  came, and the limit did nothing until swap was nearly empty — where
  the emergency path restarts WITHOUT a drain and kills every worker.
  Now: a breach starts the planned drain only at a quiet moment (at
  most `quiet_running_max` cards running, new limit, default 3) or once
  the footprint passes 1.5 x the threshold (then at any running count,
  still never a kill); while a drain runs it holds EVERY card, also
  those becoming ready mid-drain, and releases exactly the cards it
  held — every hold generation, with the crash-durable trail a
  daemon-restart replay reads. A breach over a busier cluster holds
  NOTHING and says so: the row reads
  `waiting-for-a-quiet-moment` with the footprint and the running
  count, re-checked every tick, and the cluster keeps working. Two more
  honesty fixes from the same episode: the drain budget — now
  `planned_drain_s` (default 3600 s, retiring `drain_timeout_s`) — is
  bounded on BOTH clocks, the counted polls and a real monotonic
  reading, whichever expires first (a 600 s bound had been running 29
  real minutes because a ~30-board scan costs more than a poll), and
  the status row stays fresh DURING a drain — `draining, N running,
  since HH:MM` — instead of reporting OK on a 20-minute-old sample for
  the whole wait. Both new limits are set with the same
  `hscc gateway-leak set` grammar, floors and sources as every other
  guard limit.

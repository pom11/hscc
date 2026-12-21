# AUDIT — :4000 worker-proxy watchdog / repair / replay

Task: `t_c55dd0fd` (HSCC-AUDIT-2026-12 child). READ-ONLY audit — no fixes.
Base: `origin/main` @ `baaf6a23c4`. All `health.py` line refs are against that
commit (the stale local checkout has different line numbers).

Scope per card: verdict flapping, TCC-denied handling, replay caps,
state-file lifecycle — BEYOND the known RT-9 defect (`t_9c8528df`, shipped as
OPEN draft PR 1037, NOT in this base — `_proxy_clear_stale_state_before_replay`
does not exist in `hscc_daemon/health.py` at `baaf6a23c4`; verified via
`grep -c` → 0).

## Method

Read cover-to-cover: `check_proxy` (`hscc_daemon/health.py:3757-4703`) and the
whole proxy seam — probes/health (`:1180-1440`), TCC block (`:1441-1627`),
restart/cooldown/streak/in-flight (`:1739-2039`), verdict logging
(`:2042-2191`), liveness/listener (`:2561-2619`), detached replay + verify
(`:2622-2729`), reap (`:2732-2802`), verified stop (`:2861-3010`), orphan
repair (`:3013-3149`), identity (`:3152-3410`), scoped drift repair
(`:3411-3553`), adopt (`:3556-3592`), repair verdict / escalate / stall
(`:3594-3756`). State surface: `hscc_daemon/state.py` (175 lines).

## Findings

(sections filled in below; each carries file:line | business-logic statement |
repro | severity | CONFIRMED/UNVERIFIED)

### F1 — Replay "verify" is port-presence only: an orphan listener resolves the replay as VERIFIED and clears the failed-replay streak

**file:line**

**business-logic statement**

**repro**

**severity / tag**

### F2 — In-flight observation claims "replay PID is listening" without any identity check on the observed owner

**file:line**

**business-logic statement**

**repro**

**severity / tag**

### F3 — Successful SCOPED drift-repair ticks increment `relaunch_streak`, which is the gate that later refuses detached replays of a genuinely dead proxy

**file:line**

**business-logic statement**

**repro**

**severity / tag**

### F4 — Operator-facing remediation text points at the wrong path for `proxy-replay.log`

**file:line**

**business-logic statement**

**repro**

**severity / tag**

## Cross-links / non-findings (checked, correct as designed)

- RT-9 stale-state replay deadlock (`t_9c8528df`): known, PR 1037 OPEN, not in
  base — not re-filed here.
- Verdict logging tick accounting / baseline-vs-transition
  (`:2128-2191`): verified correct by read (single line per tick, durable
  block, heartbeat `% every`).
- Cooldown carry rules (`:4635-4678`): suppressed/deferred/paused/inflight/
  capped ticks carry `last_relaunch`, `cooldown_s`, `stall_alerted_at`
  verbatim — no perpetual-window bug.
- In-memory drift counters (`:104-132`): documented as deliberate ("a daemon
  restart may re-attempt; it may not double-issue inside a window").

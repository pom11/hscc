# AUDIT — :4000 worker-proxy watchdog / repair / replay

Task: `t_c55dd0fd` (HSCC-AUDIT-2026-12 child; parent manifest `t_b87673cb` per
the lineage comment on the card). READ-ONLY audit — no fixes.
Base: `origin/main` @ `baaf6a23c4`. All `health.py` line refs are against that
commit (a stale local checkout at a different commit shifts every number —
re-verified against this base).

Scope per card: verdict flapping, TCC-denied handling, replay caps,
state-file lifecycle — BEYOND the known RT-9 defect (`t_9c8528df`, shipped as
draft PR 1037, still OPEN / NOT in this base —
`grep -c _proxy_clear_stale_state_before_replay hscc_daemon/health.py` → `0`).

Repro rigs are pytest files driving the module's own seams (STATE_DIR to a
tmp dir, probes/listener/lease stubbed). They are NOT committed here (audit
card = no fixes; the pins belong to the fix card). Their printed output below
is real command output.

## Method

Read cover-to-cover: `check_proxy` (`hscc_daemon/health.py:3757-4703`) and the
whole proxy seam — probes/health (`:1180-1440`), TCC block (`:1441-1627`),
restart/cooldown/streak/in-flight (`:1739-2039`), verdict logging
(`:2042-2191`), liveness/listener (`:2561-2619`), detached replay + verify
(`:2622-2729`), reap (`:2732-2802`), verified stop (`:2861-3010`), orphan
repair (`:3013-3149`), identity (`:3152-3410`), scoped drift repair
(`:3411-3553`), adopt (`:3556-3592`), repair verdict / escalate / stall
(`:3594-3756`). State surface: `hscc_daemon/state.py` (all 175 lines).
RT-9 card + PR-1037 status re-checked live (`gh pr view 1037` → OPEN).

## Findings

### F1 — CONFIRMED — Replay "verification" is port-presence only: an UNTRACKED foreign listener resolves the replay as VERIFIED, reports the tick OK, and clears the durable failed-replay streak

**file:line** — `hscc_daemon/health.py:2712-2720` (`_proxy_replay_and_verify`:
`owner, _cmd = listen()` … `verified = owner is not None`, `ok = owner is not
None`), consumed at `:4539-4540` (`if r.get("verified") and ok: new_streak =
0`), returned as the tick's success at `:4703`.

**business-logic statement** — Every other repair path verifies IDENTITY, not
presence: `_proxy_repair_orphan` proves the port owner via
`_pid_ancestry_walk` (`:3119-3120`) and treats an unproven chain as
UNVERIFIED (`:3121-3129`); `_proxy_adopt_backends` accepts only
`PROXY_TRUSTED_KINDS` (`:3581`); the reap refuses on an unreadable chain
(`:2762-2768`). The standing rule (file comment `:3182-3184`): "a FOREIGN
listener is still never trusted — the F4 orphan posture is unchanged."
`_proxy_replay_and_verify` breaks it: ANY owner — foreign, untracked,
cmdline-irrelevant — resolves the replay as success, zeroes the streak, and
writes `ok: true / restart_state: verified`.

**repro** (actual output, fenced rig, `check_proxy()` end-to-end — orphan
listener on :4000, `sparkrun proxy status` records NO proxy, recorded argv
present, seeded `relaunch_streak: 2`):

```
RETURN: True
SPAWNED: [['sparkrun', 'proxy', 'start', ...]]
ROW: {
 "ok": true, "relaunched": true,
 "restart_state": "verified", "restart_verified": true, "restart_pid": 77777,
 "relaunch_streak": null,                      # was 2 — CLEARED
 "liveness": {"listening_pid": 8801, "tracked_pid": null},
 "message": "replayed recorded argv detached — listening on :4000 verified"
}
```

The row itself names the contradiction: `tracked_pid: null` while
`restart_verified: true`. Meanwhile the detached child (the replayed
`sparkrun proxy start`, PID 77777 in the rig) runs for real — sparkrun's
state is empty so it does NOT refuse; with :4000 taken it is exactly the
2026-10-15 incident shape ("the new instance silently binds another port
(:1708) while the orphan keeps :4000", `:2237-2239`).

**severity** — HIGH. False-green on the fleet's only entrypoint is the exact
class this file documents against (RT-9's card: a 1h44m outage representable
as all-OK). Reproduced failure shown. Cross-link: PR 1037's
`_proxy_clear_stale_state_before_replay` REFUSES to replay when a live
listener owns :4000 — the reviewer-approved direction already guards this
shape at issue-time; this finding asks the fix card to extend the guard to
the VERDICT side (verified must mean identity, per the F4 posture), because
the branch exists and is live on `main` independent of 1037.

### F2 — CONFIRMED (by trace; runtime pin LEFT) — In-flight observation repeats F1's presence-only rule AND prints a false identity claim

**file:line** — `hscc_daemon/health.py:4173-4184`:
`owner, owner_cmd = _proxy_listener()` → `verified = owner is not None`,
message `"in-flight replay PID {replay_pid} is listening on :4000 (owner PID
{owner})"`.

**business-logic statement** — The comment at `:4534-4535` defines the
invariant: "observing the recorded child on the port is recovery." The code
never compares the owner to the recorded child (not even descendant-wise); a
foreign PID that binds :4000 during the replay window resolves the row
`restart_state: verified`, and the printed/logged line attributes another
process's socket to the replay child. Same root cause as F1, different
branch, different lie in the log text.

**repro** — not runtime-pinned: first rig attempt mis-seeded an unfenced
child pid and fell through to the live start path (see
"Repro-disclosure incident" below). The predicate at `:4174` is one
statement; the same predicate is runtime-proven wrong in F1's output.
Runtime pin + a green assertion pair belongs to the fix card.

**severity** — MEDIUM.

### F3 — CONFIRMED — Successful SCOPED drift-repair ticks increment `relaunch_streak`; the inflated streak then caps detached replays of a GENUINELY dead proxy

**file:line** — scoped branch writes `r = {"ok": True, "scoped": True, …}`
with NO `verified` key (`:4378-4379`); `attempted = True` is set for the
whole attempt branch (`:4243`); streak rule
`new_streak = prev_streak + (1 if attempted else 0)` (`:4542`); durable write
at `:4630-4634`; gate `replay_capped = … prev_streak >=
PROXY_RELAUNCH_MAX_CONSECUTIVE` (`:4090-4091`) consumed at `:4195-4211`
("not spawning another detached replay").

**business-logic statement** — `relaunch_streak` is the counter whose ONLY
documented jobs are: bound the detached-REPLAY loop (t_e2f9a9ad), arm
escalation, and raise the stall alarm. Its docstring (`:1873-1879`) says
"Consecutive FAILED RELAUNCH attempts". A scoped unit-recreate is not a
relaunch attempt, and a handled one is not a failure — yet it increments the
counter. Consequence: a drift episode that rides its per-unit cooldown
(t_46f124bb is the measured 44-recreate precedent) pushes the GLOBAL streak
to 3 with `not ok` never true (`:4564` keeps every scoped tick silent), and
the NEXT genuine dead-:4000 tick is `replay_capped` from its very first
attempt — the watchdog pages instead of replaying.

**repro** (actual output, fenced rig — dead-only drift, `_repair_drifted_backends`
stubbed to return handled):

```
F3 RETURN: True | ok row: True | relaunch_streak: 1
FAILED assert 1 in (None, 0)
```

A tick that reported success (`ok: true`) raised the failed-relaunch counter.
One such tick per ~cooldown on each drifting backend, and the replay cap
(`PROXY_RELAUNCH_MAX_CONSECUTIVE=3`, `:1846`) arms for a fault that was never
attempted, let alone failed.

**severity** — MEDIUM. CONFIRMED (increment reproduced; the capping
consequence is the code path at `:4090` applied to the reproduced value).

### F4 — CONFIRMED — Operator remediation names a path where the replay log is NOT

**file:line** — `hscc_daemon/verify.py:3251` (`next_step` for the
`proxy_watchdog` row): "check the replay log (~/.hscc/logs/proxy-replay.log)".
The writer: `hscc_daemon/health.py:2649` —
`os.path.join(_state.STATE_DIR, PROXY_REPLAY_LOG_NAME)` with
`STATE_DIR = ~/.hscc/state` (`state.py:8`) → the file lives at
`~/.hscc/state/proxy-replay.log`.

**repro** (measured on this host):

```
$ ls -la ~/.hscc/state/proxy-replay.log ~/.hscc/logs/proxy-replay.log
-rw-------@ 1 <user> staff 26980 Dec 21 07:13 ~/.hscc/state/proxy-replay.log
ls: ~/.hscc/logs/proxy-replay.log: No such file or directory
```

**severity** — LOW. CONFIRMED. During a :4000 outage the verify row's next-step
sends the operator to a nonexistent file. Note the state-lifecycle smell:
the append-only replay log (no rotation, unlike `litellm.log`'s archive path)
grows inside `STATE_DIR` itself; nothing prunes it.

## F5 — CONFIRMED — LIVE-EFFECT — This audit's own unfenced repro restarted the live :4000 proxy (:4000 down 12:47-12:51 local)

**file:line** — repro defect, not shipped code: the rig called
`health.check_proxy()` with probes stubbed but `run_cmd`/`subprocess.Popen`
NOT stubbed and `_sparkrun_exec_argv` left as identity; the tick fell
through to the plain-relaunch branch and the real command at
`health.py:4473` (`run_cmd(start_argv, timeout=90)` with `--restart`,
`:4470-4471`) reached the real sparkrun binary.

**business-logic statement** — An audit repro must never let argv reach a
real binary: the operator directive (12:5x) makes this a standing rule
(stub Popen/run_cmd AND assert the stub was called; never touch :4000,
`~/.cache/sparkrun`, or launchctl).

**repro / evidence (reviewer-verified)** — daemon check-log brackets the
event: 10:46:45Z / 10:47:46Z (12:46:45 / 12:47:46 local); live proxy
restarted 12:46:49-12:47:10; :4000 DOWN 12:47-12:51; healed by the
watchdog's own detached replay (attempt 2). Worker-side corroboration at
12:50-12:53: new listener PID 33196, `ps -o lstart` = 12:50:48;
`curl :4000/v1/models` 200 + full catalogue. Disclosed on card
`t_c55dd0fd` (comment 4444) and corrected to the reviewer's timestamps
per the mid-run directive. All repro rigs deleted (quarantined; directive
(a)). Remaining evidence this run: read-only traces + the fenced F1/F3
output above — both F1/F3 rigs stubbed `_proxy_popen`; F3's scoped branch
issues no command; F1's only spawn path was the fake.

## Cross-links / non-findings (checked, correct as designed)

- RT-9 stale-state replay deadlock (`t_9c8528df`): known, PR 1037 OPEN, not
  in base — not re-filed.
- Verdict logging tick accounting / baseline-vs-transition (`:2128-2191`):
  single line per tick, durable block, heartbeat `% every`, cold-start
  baseline never claims a transition — verified correct by read. No
  hysteresis on GREEN↔UNHEALTHY flapping, but the flapping detector is
  LOGGING, not remediation, and the per-tick completion trade-off is
  explicitly documented (`:3998-4003`). No finding.
- Cooldown/stamp carry rules (`:4635-4678`): suppressed/deferred/paused/
  inflight/capped ticks carry `last_relaunch`, `cooldown_s`,
  `stall_alerted_at` verbatim — no perpetual-window bug either direction.
- TCC handling (`:4014-4029`, `:4454-4506`, `:1504-1584`): classifier
  tri-state (`backends_all_healthy is True` only), foreign-argv replay
  excluded under TCC (`:4260 not tcc`), port-up never accepted as recovery
  (`_proxy_tcc_verify_recovery` requires a real completion), alert on
  DETECTION with durable throttle, cleared by the healthy rewrite —
  consistent, no gap found.
- In-memory drift counters (`:104-132`): deliberate, documented
  ("a daemon restart may re-attempt; it may not double-issue inside a
  window"). Not filed.
- `write_state` atomicity (`state.py:116-131`): per-writer unique tmp +
  `os.replace`; persist_disabled overlay for CLI runs. No finding.
- `_proxy_start_hosts` empty-filter fallback (`:1798-1810`): passes the
  full list loudly rather than `--hosts ""`. No finding.

## LEFT (for follow-up cards, this audit ships no fixes)

1. F1/F2 fix card: replay/in-flight verification must prove identity
   (owner == recorded child OR bounded-descendant, per
   `_pid_ancestry_walk`), and an owner present while identity is unproven
   must fall to the reap's domain, never to `verified`.
2. F2 runtime pin (green-state assertion pair), deferred per
   repro-disclosure above.
3. F3: a handled scoped tick should leave the global streak alone (or the
   streak should split per-path); decide at fix time — naming it here is a
   design call for that card.
4. F4 one-line text fix + decide whether proxy-replay.log rotates.

## Fix pass (this PR, 2026-12-24)

The reviewer 12-24 order turned this audit doc PR into the fix card. Status
per finding, one commit per finding-file; each repro was authored on this
branch (this audit committed none, per its own rule) and is green:

- **F1 — FIXED.** `_proxy_replay_and_verify` verifies via the same
  tri-state `_pid_ancestry_walk` every other identity verdict uses
  (owner == replay child or a bounded descendant of it). Foreign or
  unproven => not verified; the output names the real owner instead of
  attributing its socket to the replay PID.
  Pin: `hscc_daemon/tests/test_proxy_replay_identity_f1_t_c55dd0fd.py`.
- **F2 — FIXED, runtime pin shipped** (the green assertion pair LEFT by
  this audit): the in-flight observation branch consults the same walk
  against the recorded replay PID; a foreign owner resolves the tick NOT
  verified, no second spawn, no re-strike.
  Pin: `test_health.py::TestProxyLivenessReplay::test_foreign_owner_during_the_replay_window_never_verifies`.
- **F3 — FIXED, design call taken here** (LEFT-3's minimal half): a
  handled scoped tick leaves the global streak exactly as found — not
  incremented (not a failed relaunch), not cleared (no gateway verdict
  was proven). Per-path streak splitting stays a named future design,
  not done here.
  Pin: `hscc_daemon/tests/test_proxy_scoped_streak_f3_t_c55dd0fd.py`.
- **F4 — TEXT FIXED** (the path is now the writer's real path).
  **LEFT OPEN:** whether `proxy-replay.log` rotates (append-only inside
  STATE_DIR, nothing prunes it — belongs to its own card).
  Pin: `test_verify_w4_blind_spots.py::TestCheckProxyWatchdog::test_next_step_names_where_the_replay_log_ACTUALLY_lives`.
- **F5 — standing rule honored, no shipped-code fix.** The defect was
  repro discipline, not product code; every rig added by this fix pass
  stubs `_proxy_popen`/`run_cmd` and (F1) asserts the spawn fake was the
  path taken. No test on this branch touches :4000, sparkrun state, or
  launchctl — the suite's sparkrun-fence conftest reports 0 real execs.

# AUDIT — daemon periodic streams + health verdicts (2026-12)

Task: t_266ac644 (HSCC-AUDIT-2026-12 child). Read-only audit of the daemon
periodic streams / verdict machinery: `PERIODIC_INTERVALS` SOT, daemon.log
producers, verdict correctness, stream liveness, silent-stall classes
(proxy-outage class: per-minute ERROR lines while status reads OK).

NO fixes in this card. Every finding: file:line | business-logic statement |
concrete repro or failing test | severity | CONFIRMED/UNVERIFIED.

Status: COMPLETE (see bottom for findings tally).

## Method

- Read `hscc_daemon/daemon_ops.py` (PERIODIC_INTERVALS SOT + loop),
  `verify.py`, `lifecycle.py`, `trigger.py`, `dispatcher_wedge.py`,
  `node_pause_exec.py`, `orch_waker.py`, `merge_queue.py` stream wiring.
- Cross-check each stream's CHECKS entry vs its producer's actual cadence.
- Repro commands are recorded verbatim under each finding.

## Findings

Repro harness for F1–F3: `repro_streams.py` (kept in this task's workspace,
not in the repo; run 2026-12-21 under a throwaway HOME, sandbox dir
`sandhome/`; verbatim output quoted per finding).

---

### F1 — `check_heartbeat` reports ok=True when its fleet data is unreadable

- **Where:** `hscc_daemon/health.py:4869` (`data["ok"] = True`, unconditional)
  vs `health.py:4822-4825` (fleet read failure stores
  `data["fleet"]["error"]` and continues).
- **What SHOULD happen:** a stream's `ok` must reflect what the check actually
  verified. This codebase's own rule — GAP-F-2, `verify.py:734-735`: "an
  aggregate that asserts nothing must not claim health" — requires a check
  whose subject could not be read to assert UNVERIFIED or False, not True.
  (RT-1 class: "nothing that cannot see may report as clean".)
- **Repro (reproduced):** R1 — with no `agents.json`, `health.check_heartbeat()`
  writes `{"ok": true, "fleet": {"error": "agents.json not found"}}`:
  ```
  ok = True | fleet = {'error': 'agents.json not found'}
  ```
  `hscc verify`'s daemon_streams row then counts the heartbeat stream healthy;
  the fleet block being unreadable is visible nowhere.
- **Severity:** MEDIUM. The heartbeat stream's other payload (system info) is
  informational and its failure paths genuinely carry no assertion; but the
  fleet half silently degrades to ok=True on error, so a corrupt/removed
  `agents.json` is a permanent green row.
- **Tag:** CONFIRMED (reproduced above; no live state touched).

Note: `health.py:4795` docstring also says "Heartbeat check (every 60s)" —
SOT is `heartbeat: 300` (`daemon_ops.py:33`). See F4 for the class.

---

### F2 — Recovery threads are unobservable: per-tick ERROR log spam with no surface, and no respawn

- **Where:**
  - `hscc_daemon/daemon_ops.py:942-957` (`run_engine_wedge_recover_loop`) —
    a per-tick `except Exception: log(..., "ERROR")` then `wait(60)`; nothing
    else consumes the loop's existence.
  - `hscc_daemon/recover.py:47` — engine recovery bookkeeping lives in
    `~/.hscc/recover.json`, WRITTEN only on attempt/gave-up paths
    (`recover.py:439,636`) and read back only inside `recover.py`
    (grep `recover.json|RECOVER_STATE_FILE` over `hscc_daemon/` +
    `plugins/` outside tests: zero consumers; the only verify row found,
    `verify.py:2847` `check_dispatcher_self_heal`, reads the *dispatcher*
    latch `~/.hscc/dispatcher_recover.json`, a different file).
  - `hscc_daemon/daemon_ops.py:959-995` (`run_dispatcher_wedge_recover_loop`
    + `merged_pr_resolve.tick()`), same pattern.
- **What SHOULD happen:** every daemon-side supervision thread is
  observable — the 20 CHECKS streams stamp a state file every tick and are
  respawned by `_run_supervised_periodic` (`daemon_ops.py:677-703`). A
  self-heal path that has died, or that fails every tick, must not present as
  healthy: per the operator's proxy-outage class, ERROR lines recurring on a
  check cadence while every verdict surface reads OK is exactly the silent
  failure this audit exists to catch.
- **Evidence:**
  1. Persistent exception in `recover_engine_wedge()` → `daemon.log` gains
     "Engine-wedge recovery error: …" every `RECOVER_CHECK_INTERVAL` (60 s,
     env-overridable) forever; no stream, verify row, or doctor row consumes
     recover.json or the loop's liveness — status reads OK indefinitely.
     (Code-traced: `daemon_ops.py:952-957` + grep above. Not reproduced as a
     live fault — the loop body is a closure inside `run_daemon_loop` and
     cannot be driven without booting the daemon.)
  2. Liveness assertion from absence: R3 — `check_dispatcher_self_heal`
     returns green on a MISSING latch file:
     ```
     {'name': 'dispatcher_self_heal', 'ok': True, 'detail': 'armed — no
      restart recorded yet (self-heal will act on a confirmed wedge)'}
     ```
     A dispatcher-recovery thread that died (or was never started) reads
     identically: "armed" is claimed from the absence of a record, which
     cannot distinguish never-started, dead, and healthy.
  3. No respawn wrapper: the five helper loops
     (`run_autodown_loop`, `run_engine_wedge_recover_loop`,
     `run_dispatcher_wedge_recover_loop`, `run_watchdog_loop`,
     `run_trigger_loop`) catch `Exception` only — a `BaseException` escaping
     a tick ends the thread permanently with no restart, precisely the class
     `_run_periodic`/`_run_supervised_periodic` were written against
     (`daemon_ops.py:645-703` docstrings). For watchdog/triggers/autodown the
     LOSS OF DETECTION is still caught late via stream staleness
     (`watchdog.json` / `triggers.json` / interlock snapshot go stale within
     the 600 s floor); for the two recovery loops nothing goes stale, so
     LOSS OF REMEDIATION is caught never.
- **Severity:** HIGH (detection stays observable; the paired remediation
  path can be dead while its probe stream stays green, and a permanently
  failing recovery tick is log-only, forever). NOT claimed critical: the
  ERROR-spam mode was code-traced, not reproduced live.
- **Tag:** CONFIRMED (code paths + R3 repro) for observability gap; the
  BaseException thread-death trigger is UNVERIFIED as a live occurrence.

---

### F3 — A stream present in PERIODIC_INTERVALS but absent from CHECKS spawns nothing and is judged by nothing

- **Where:** `hscc_daemon/daemon_ops.py:998-1008` — the thread-spawn loop
  does `check_fn = CHECKS.get(stream_name); if check_fn:` with no `else`
  (no log, no error). Consumer side: `verify.py:841` iterates
  `sorted(json_files)` — only files that EXIST are judged.
- **What SHOULD happen:** the SOT's own contract (`daemon_ops.py:326-330`):
  "each entry gets a `check_*` function, a state file under `~/.hscc/state`
  and a row in `hscc status`". A declared stream with no body, and any stream
  whose file is missing entirely, must surface — a missing producer is the
  darkest possible stream.
- **Repro (reproduced):** R2 — state dir containing ONE fresh stream file
  (of the 20 CHECKS + 2 loop streams the daemon is expected to stamp):
  ```
  {'name': 'daemon_streams', 'ok': True, 'detail': 'all 1 streams healthy'}
  ```
  20 never-stamped streams produce zero signal on any path.
- **Severity:** MEDIUM. Latent today — cross-checked all 22
  `PERIODIC_INTERVALS` keys this run: the 20 non-loop keys each have a CHECKS
  entry (every stream constant resolves: `dispatcher_wedge.py:108`,
  `gateway_leak.py:56`, `kanban_pause.py:680`, `main_wakeups.py:72`,
  `merge_queue.py:102`, `metrics_history.py:98`,
  `node_pause_exec.py:1741`, `orch_waker.py:2541`, `post_boot.py:129`,
  `proxy_stall.py:56`, `stream_silence.py:78`, `health.py:6577`), and a
  daemon that never starts produces no files at all (other rows cover that).
  But nothing pins the agreement, and the freshness sweep cannot see a
  missing file, so the class is unguarded for future drift.
- **Tag:** CONFIRMED (reproduced; agreement verified manually this run).

---

### F4 — Cadences restated in prose disagree with the SOT

- **Where:**
  - `hscc_daemon/health.py:4795` — "Heartbeat check (every 60s)";
    SOT `heartbeat: 300` (`daemon_ops.py:33`).
  - `hscc_daemon/health.py:4876` — "NAS check (every 30s)";
    SOT `nas: 900` (`daemon_ops.py:34`).
  - `hscc_daemon/health.py:109` — "check_proxy ticks ~every 30 s";
    SOT `proxy: 60` (`daemon_ops.py:34`).
- **What SHOULD happen:** `daemon_ops.py:22-31` declares PERIODIC_INTERVALS
  the single source of truth for cadence and explicitly exists to stop
  restated numbers from drifting (the "cries wolf" bug family). Prose
  cadences 2x-30x off the SOT mislead exactly the reader the SOT is for.
  (`GAP-B-6`, `daemon_ops.py:70-87`, removed the same class of drift from the
  two loop bodies — the docstrings were not swept.)
- **Repro:** the three reads above; no behaviour failure claimed.
- **Severity:** LOW (documentation drift; no runtime effect).
- **Tag:** CONFIRMED (file:line comparisons).

---

## Verified-correct observations (no finding)

- All 22 stream-name constants agree with `PERIODIC_INTERVALS` keys (list in
  F3), so `verify._limit_for()` (which keys by file stem) resolves a real
  cadence for every stream — no stream silently falls to the flat 600 s
  window via a name mismatch.
- `_limit_for` math (`verify.py:794-798`): every declared cadence yields the
  documented `max(600, 2*cadence+90)`; nas:900 → 1890 s as the anti-wolf
  comment claims.
- Stream-state schema defence (`verify.py:860-880`): non-dict JSON is named
  and skipped, never fatal; dict-with-no-assertion goes UNVERIFIED. Matches
  GAP-F-1/GAP-F-2 contracts as documented.
- Non-stream exclusion set (`verify.py:683-689`) covers the 5 known
  non-periodic state-dir writers and is pinned by
  `tests/test_verify_state_schema.py` per its comment.
- Per-tick stamping claim checked for the CHECKS streams: each has a
  `write_state`/`write_state(STREAM…)` call site in its module (grep table
  in workspace); the "stamps on every path" per-stream claims were spot-
  checked, not exhaustively path-proven.
- Gateway liveness is fail-closed: `_gateway_job_alive()` returns None on
  UNVERIFIED and logs the ERROR (`health.py:946-958`), and per its own
  docstring `check_gateway()` treats None as NOT healthy — the per-minute
  ERROR + green-row class explicitly does NOT apply to this probe.
- `_check_multiplex_profiles()` (`health.py:964-979`) returns ok=True on
  every skip path with an explanatory message — a declared skip, matching
  the codebase's ok=True-with-reason convention; borderline for the RT
  self-audit class (RT-1 already lanes blind-but-green rows), not claimed
  as a finding here.
- The two visibility-by-design streams (proxy_stall, stream_silence —
  "tick always reports ok=True", `daemon_ops.py:98-104`) are an explicit,
  documented contract, and stream_silence additionally has its own
  informational verify row (`verify.py:966`
  `check_stream_silence_visibility`, excluded from pass/fail by design).
  Not findings; noted because their per-tick WARN/ERROR log lines are
  deliberately NOT verdict-bearing.

## Method — commands actually run

- `git worktree add … -b audit/daemon-streams-t_266ac644 origin/main`
  (base baaf6a23c4).
- Reads: daemon_ops.py (full), verify.py 590-1050 + 2847-2942, health.py
  2086-2195, 4794-4883, 915-979, grep sweeps for `write_state` / stream
  constants / `"ERROR"` sites / cadence prose.
- `python3 repro_streams.py` (sandbox HOME; full output quoted in F1-F3).

Status: COMPLETE — 4 findings (1 HIGH, 2 MEDIUM, 1 LOW), 3 reproduced
failures, 0 fixes made.

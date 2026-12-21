# AUDIT — gateway_leak guard (HSCC-AUDIT-2026-12)

Task t_f73d5f21 · Auditor: backend-engineer · 2026-12-21
Parent manifest: t_b87673cb (lineage correction per hscc-orch comment — the
t_750ec9ea id in the card body is a pre-creation placeholder).

## Scope & method

READ-ONLY audit of the guard shipped in PR 1033 (`f0aba129bb`, merged
2026-12-20) at main `baaf6a23c4`, plus the fix in flight PR 1035 (branch
`fix/gateway-leak-swap-materiality-t_e64bf159`, commit `9f675063cd`, state
OPEN). Lenses per card: sampler correctness macOS/Linux · drain-hold ledger
crash recovery · rate-limit window · kickstart fencing.

Read: `hscc_daemon/gateway_leak.py` in full (both revisions),
`tests/test_gateway_leak.py` name-level (what is pinned as intent),
wiring in `daemon_ops.py` (cadence 60 s L150, stream L902, startup hook
L808), `state.py`, `verify.py::check_daemon_streams`, `trigger.py`
state-rule loop, `cli.py::_status_for`, `suite_fence.py`,
`dispatcher_wedge._default_restart_cmd`,
`hscc-bootstrap/gateway_liveness.py` (pid/unit fields).

Ran: fenced repro drivers (`repro_fence.py` + HOME-sealed tmp home, per
operator safety directive 12:5x — subprocess.run/Popen stubbed with
attempts recorded, zero argv reaching a real binary asserted at exit).
One pre-directive sampler probe ran read-only host reads (`ps -M`,
`footprint -p`, `sysctl vm.swapusage`, pid resolve) against THIS host and
was quarantined (deleted) at the directive; its captured output is cited
as a pre-directive observation only. No Linux host here: Linux sampler
branches are code-read, NOT executed — no defect is claimed for them from
execution.

## Findings

### F1 — main: a host with NO swap configured is read as swap-exhausted → no-drain restart of a healthy gateway, every rate window

- `gateway_leak.py:786-787` (`ceiling = swap_free_mb is not None and
  swap_free_mb < cfg["swap_free_floor_mb"]`), acting at
  `gateway_leak.py:1080-1111`.
- Business logic: the ceiling means "free swap is nearly gone BECAUSE of
  the leak — skip the drain"; it must be false when the host simply has
  no swap (`/proc/meminfo` `SwapFree: 0 kB`, or macOS
  `total = 0.00M used = 0.00M free = 0.00M`): the reading is
  indistinguishable, and it is permanently true.
- Reproduced (assertion passes):
  `evaluate_sample(threads=40, footprint_gb=1.2, swap_free_mb=0.0,
  cfg=CONFIG_DEFAULTS)` → `{'sampling_ok': True, 'breach': False,
  'ceiling': True}`. A 40-thread, 1.2 GB, perfectly healthy gateway on a
  zero-swap host is kickstarted WITHOUT the drain, once per 6 h window,
  forever.
- Severity: MEDIUM. CONFIRMED.
- Relation to PR 1035: the materiality gate suppresses exactly this when
  footprint is below the 4 GB bar — see F3 for the residual.

### F2 — PR 1035: the host-pressure stamp puts the string "WARN" in a boolean-contract field; two of three consumers then report that episode as HEALTHY

- Fix side: `_tick` host-pressure branch, PR 1035 diff
  (`stamp["ok"] = "WARN"`).
- Business logic: the stream `ok` is a contract read by every consumer;
  the package's established WARN shape keeps it boolean —
  `cron_watchers.py:36` / `proxy_router.py:34` document "ok: True + a
  WARN:-prefixed detail" precisely so no consumer has to learn a third
  state.
- Consumer matrix (all traced):
  - `verify.py:882` — the sweep indicts only `ok is False`; a string can
    never be. REPRODUCED: a temp state dir holding an
    `ok="WARN"`-shaped stamp (1035 host-pressure shape, fresh) plus
    controls → verdict `…healthy`, the WARN row named nowhere in the
    detail (`'hostprobe' in r['detail']` → False).
  - `trigger.py:592` — `not state_data.get("ok")` is a truth test;
    `"WARN"` is truthy → NO `state.<stream>.degraded` pseudo-event, so
    state-based trigger rules never see it.
  - `cli.py::_status_for` — falls to `return str(ok), "—"` → the
    `hscc status` row shows `WARN` (the only surface that notices).
- The per-window event row `host_swap_pressure` does fire (the fix's own
  reporting path), so the episode is not silent in the event log — the
  defect is that the STREAM VERDICTS LIE on two surfaces while the
  comment says "the row names itself WARN/host-pressure so operators can
  tell it apart".
- Severity: MEDIUM. CONFIRMED (verify + two consumer traces).

### F3 — PR 1035 residual: a no-swap host still indicts a 4–8 GB gateway into a no-drain restart every window

- Fix side: `evaluate_sample`, PR 1035: `material = footprint_gb is not
  None and footprint_gb >= ratio × footprint_gb_threshold` (0.5 × 8 GB =
  4 GB bar).
- Business logic: materiality answers "is the gateway big enough to be
  blamed for swap pressure?" — on a host with NO swap there is no
  swap pressure to attribute; the ceiling arm should not exist at all
  when swap capacity is zero, independent of gateway size.
- Reproduced on 1035's own pure function
  (`repro_1035.py`, fenced + HOME-sealed):
  `evaluate_sample(40, 5.0, 0.0, cfg)` → `{'breach': False, 'ceiling':
  True, 'host_pressure': False}` → no-drain restart of a 5.0 GB,
  40-thread gateway (below the 8 GB breach threshold) every rate window.
- Severity: MEDIUM. CONFIRMED. (The small-gateway half of the same probe
  passes: `1.2 GB → host_pressure True, ceiling False` — the fix works
  for the 2.22.1 live misfire shape.)

### F4 — main: a second episode's plan-persist clobbers a KEPT (unreleased) trail; a daemon kill during episode 2 strands episode 1's cards forever, and a half-successful replay then CLEARS the trail

- `gateway_leak.py:534-537` — `_default_hold_dispatch` loads the record
  and overwrites `record[HOLDS_KEY]` with the NEW plan. Nothing merges
  with, or refuses to overwrite, a retained entry — and
  `gateway_leak.py:917-920` logs, on a failed release, exactly the
  promise "the holds entry is KEPT, so the next daemon start retries the
  same list" that this write destroys.
- Business logic: the trail is the ONLY thing `release_recorded_holds`
  can replay; an episode may never drop names from a trail it does not
  own. Cards blocked on `"… — resumes automatically"` with no trail are
  the forever-block class DEFECT 2 (PR 1033 review) exists to prevent.
- Reproduced end-to-end (`repro_driver.py`, fenced + HOME-sealed):
  1. disk trail = episode 1 (board hscc, `t_card_from_episode_1`,
     released-failed-kept state);
  2. episode 2 claims its window and persists its plan (board beta,
     `t_new`) — disk trail is now `{"beta": ["t_new"]}`;
     daemon killed here (the drain + verify window is ~11 min long);
  3. next boot replays: releases `beta/t_new`, episode-1 card NOT
     touched (not in the trail), and because nothing FAILED the replay
     CLEARS the entry (`gateway_leak.py:678-680`) — so no later start can
     find it either. Driver output:
     `boot replay released: ['beta/t_new'] | episode-1 card touched:
     False` / `trail after replay: None`.
- Negative result, recorded honestly: the simpler kill-free variant
  (episode 2 runs to its tail WITHOUT a plan) was tested and is
  PROTECTED — the tail write (L939-946) re-reads disk while the
  episode-start `record` dict still carries the old entry, and the final
  save resurrects it. The exposed window is specifically: non-empty new
  plan + daemon death before the tail save.
- Severity: MEDIUM. CONFIRMED.

### F5 — main: a legitimate full drain window overshoots verify's 600 s staleness limit, so the guard reports itself STALE while performing its one designed duty

- `daemon_ops.py:150` cadence 60 s → `verify.py:791-798` per-stream limit
  `max(600, 2×60+90)` = 600 s. The mutation path costs
  `drain_timeout_s` 600 (`CONFIG_DEFAULTS`, L78) + kickstart up to 30 s
  (`_run_argv` timeout, L449) + `restart_verify_timeout_s` 60 (L87) +
  the release loop — a stamp that ages past 600 s mid-sequence BY
  DESIGN.
- Business logic: `daemon_ops.py:146-152` promises "verify's per-stream
  rule … never cries wolf on an idle guard" — true for idle; a guard
  executing a full drain/restart IS cried at: the row reads
  `gateway_leak.json: stale` and fails the `daemon_streams` verify check.
- Reproduced: a 700 s-old healthy stamp →
  `verdict False | gateway_leak.json: stale (…)`; 700 s is below the
  worst-case tick duration above.
- Mitigating: transient, self-clears at the tail stamp.
- Severity: LOW. CONFIRMED.

### F6 — main: the drain's "no new dispatch" promise covers only the READY snapshot at t0; cards that become READY during the ≤600 s grace are dispatched into the kickstart

- `_default_hold_dispatch` blocks only cards whose status is `ready` at
  plan time (`gateway_leak.py:529`); the drain loop
  (`gateway_leak.py:887-898`) samples only `running_fn()` — nothing
  re-holds, and a promotion todo→ready (parent completion) or a fresh
  `kanban_create` lands READY mid-drain and is dispatched.
- Business logic: the module docstring promises the restart is
  "drained — no new dispatch, running workers given a bounded grace"; a
  worker dispatched at t+120 s is a RUNNING worker at kickstart —
  precisely the worker the drain exists to protect.
- Evidence: code trace (loop body has no re-hold; block writes happen
  once, pre-loop). Not reproduced against a live board — no board was
  touched (safety directive), so no executable demo is claimed.
- Severity: MEDIUM. UNVERIFIED (code-traced only).

### F7 — main: a future last_restart_at (clock step-back) stretches the rate-limit lockout beyond the window

- `gateway_leak.py:842-849` — `since = now - last`; a negative `since`
  passes the `< rate_limit_s` test and the returned wait is
  `rate_limit_s - since` (= window + skew).
- Business logic: the window is a contract "at most one restart per 6 h";
  it should bound lockout too, not just re-entry.
- Reproduced: `run_restart(record={"last_restart_at": now + 3600}, …)` →
  `{'action': 'rate-limited', 'seconds_until_next': 25200.0}` — a 1 h
  clock skew inflates the guard's blind period to 7 h.
- Adjacent, PINNED INTENT (not claimed as a defect): a garbage
  `last_restart_at` fails open TO acting (`L845-846`, comment
  "treat as 'never', fail open to acting") — reproduced: kickstart
  called.
- Severity: LOW. CONFIRMED.

### Observations (no fix proposed — recorded for the RT stream)

- Sampling-unavailable stamps `ok=True` GREEN (reproduced:
  `status='sampling-unavailable'`, `ok=True`) — PINNED intent at
  `test_gateway_leak.py:159`, but in tension with this repo's own RT
  principle (cf. `gateway_probe.py:20-24`: "a check that cannot see the
  gateway must not advertise that it can" → not-ok). The RT-* lanes are
  the home for this shape; no gateway_leak-side fix is proposed here.
- Linux kickstart fallback name: `gateway_leak.py:437` falls back to
  unit `"ai.hermes.gateway"` but the real systemd unit is
  `"hermes-gateway"` (`hscc-bootstrap/gateway_liveness.py:73`). Only
  reached when the liveness loader itself fails; the consequence is a
  visible `restart-failed`, not a wrong-target kill. Code-traced, LOW.
- Pre-directive live observation (host reads, 12:4x): this host was
  sitting at `free = 343.25M` swap — UNDER the 500 MB floor — with the
  gateway at a post-kickstart footprint (≈1.7 GB) below 1035's 4 GB
  bar. That is the 2.22.1 misfire condition live, and it is the strongest
  argument that 1035's materiality gate is directionally right (subject
  to F2/F3).

## What checked out (lens conclusions)

- **Sampler correctness (macOS):** shapes verified on-host before the
  directive — `ps -M` header form (header-subtraction heuristic matches),
  `vm.swapusage` incl. the `(encrypted)` suffix parses
  (`parsed free: 359923712.0`), `_parse_size` unit-required law
  (bare-number → None) holds, footprint 2026 header shape parses while
  indented table rows are ignored (`_parse_footprint_cli` indent rule +
  the pinned test). UNKNOWN-is-never-0 discipline is consistent across
  the sampling layer: every parse failure path returns None and
  `evaluate_sample` acts on nothing.
- **Sampler (Linux):** code-read only — regexes for
  `/proc/meminfo SwapFree` and `/proc/<pid>/status Threads/VmRSS` match
  the standard shapes; no Linux host was available, so nothing is
  claimed either way from execution.
- **Kickstart fencing:** sound. `suite_fence.under_pytest()` checks both
  `sys.modules` (in-suite process) and `PYTEST_CURRENT_TEST` (which
  crosses spawn to children — the incident class it exists for);
  `_default_kickstart` refuses BEFORE any fork and returns a failure
  dict rather than raising, so a forgotten seam surfaces as
  restart-failed. The macOS argv is the operator-approved
  `launchctl kickstart -k gui/<uid>/ai.hermes.gateway` via
  `dispatcher_wedge._default_restart_cmd` (single label source).
- **Rate-limit core:** promise-before-action is correctly implemented —
  the window is claimed and fsync'd BEFORE any mutation (L860-870), a
  failed claim aborts before kickstart (reproduced in-suite at
  `test_record_save_failure_refuses_the_kickstart`), and the ceiling path
  does NOT bypass the limiter.
- **Drain counting:** the empty-vs-error split (empty board = 0 running,
  read error = UNKNOWN, UNKNOWN never reads as "drained") is correct and
  pinned (`test_drain_*` trio).
- **Honesty of this audit's own process:** one hypothesis (episode-2
  clear-wipe on the normal path) was REPRODUCED AGAINST — the tail
  resurrection protects it; F4 records only the surviving window.

## Repro artifacts

Fenced drivers (subprocess.run/Popen stubbed + assert-at-exit, HOME
sealed to the operator-named tmp dir, ran from this card's worktrees
only): `repro_driver.py` (P2a/P2b/P2c/F3-replay/F4 — main @
`baaf6a23c4`), `repro_1035.py` (F5 a/b — 1035 @ `9f675063cd`), fence in
`repro_fence.py`. Their verbatim outputs are quoted inline above. The
pre-directive sampler probe was quarantined per the directive; only its
captured values are cited.

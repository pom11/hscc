# AUDIT — kanban dispatch, caps, waker (HSCC-AUDIT-2026-12 child, t_ceda8908)

Date: 2026-12-21 · Auditor: backend-engineer · Mode: READ-ONLY (no fixes in this card)

## Scope

Five surfaces, per the operator ask:

1. **Dispatcher slot math (the "6/2 caps")** — how hscc's `dispatcher_wedge.py`
   judges capacity vs how hermes (`hermes_cli/kanban_db_dispatch.py`) enforces it.
2. **Claim / reclaim** — the dispatcher's claim and stale-reclaim path as hscc reads it.
3. **Crash / GIVE-UP handling** — the 22:37:47 triple-saturation class.
4. **Waker emission correctness** — `hscc_daemon/orch_waker.py`.
5. **Pause/resume state** — `hscc_daemon/kanban_pause.py`.

## Method

Read code at pinned refs; every finding cites `file:line` + a business-logic
statement + a concrete repro command or failing test. Critical severity is only
claimed where a reproduced failure is shown in this doc.

SAFETY DIRECTIVE 12:5x (operator, live): every repro here runs ONLY from this
card's worktree with `HSCC_STATE_DIR` pointed at a scratch dir; any repro that
could reach `subprocess.Popen`/`run` (health.py, sparkrun, relaunch) must
monkeypatch those AND assert the stub was called — argv must never reach a real
binary. No repro touches `:4000`, `~/.cache/sparkrun`, live `~/.hscc` state, or
launchctl. Board DB reads in this audit are `sqlite3 file:…?mode=ro` SELECTs only.

Code under audit (pinned):
- hscc @ `baaf6a23c4` (origin/main, 2026-12-21)
- hermes runtime @ `<hermes-install>` (`/Users/<operator>/.hermes/hermes-agent`),
  `Hermes Agent v1.0.2+7.gc1abcb2.dirty`

Live config (root `~/.hermes/config.yaml`, kanban block):
`max_in_progress: 10`, `max_in_progress_per_profile: 3`,
`dispatch_stale_timeout_seconds: 1800`, `dispatch_interval_seconds: 60`,
`failure_limit: 3`.

Note on the "6/2": no config on this host sets 6/2 today (root config is 10/3;
no per-profile config overrides found: `grep -rn max_in_progress
~/.hermes/profiles/*/config.yaml` → no hits). The 6 is visible in code as a
live-observed global cap in a `dispatcher_wedge.py` comment; the audit therefore
treats "6/2" as the *incident-era* config class and audits the slot math, which
is config-independent.

## Findings

### A. Per-board read error drops that board's running tasks from the fleet total → false GENUINE STALL on a healthy, at-capacity fleet — **HIGH, CONFIRMED**

- **Where**: `hscc_daemon/dispatcher_wedge.py:703-707` (errored board `continue`d
  before `total_running` sums), `:722-723` (`global_at_capacity` from the
  shrunken total), `:932-966` (`evaluate_stall_tick` never consults
  `capture["errors"]`).
- **Business logic (what SHOULD happen)**: hermes enforces
  `kanban.max_in_progress` fleet-wide (`hermes_cli/kanban_db_dispatch.py:2170-2176`,
  `total_running = running_count + count_running_tasks_other_boards(board)`),
  so a board whose rows cannot be READ has an UNKNOWN running count and the
  fleet's roominess is unknowable — no board may be declared roomy. The module
  already applies exactly this posture when the kanban lib is wholesale
  unreachable: fail SAFE, green, no detection (`dispatcher_wedge.py:1064-1074`).
  A per-board read error must not flip that to fail-CRITICAL by silently
  counting the unreadable board as zero-running.
- **Repro (GREEN, this card)**:
  `hscc_daemon/tests/test_dispatcher_wedge_error_masks_capacity_t_ceda8908.py`
  — two boards, cap=2, fleet genuinely at capacity; drop board a's table (busy
  DB / mid-archival / backup — ordinary production faults) and the SAME
  physical state now DECLARES a stall (`total_running=0`,
  `roomy_spawnable=['b']`, `errors` non-empty, `change=+1`). Run under the
  repo's sparkrun/GH fences (fence lines printed), fakes-only,
  `HSCC_STATE_DIR=$(mktemp -d)`.
  A second test pins by source-inspection that `errors` is captured to the
  stream (`:1102`) but is absent from the stall predicate.
- **Downstream (read, not reproduced end-to-end — hence HIGH not CRITICAL)**:
  a DECLARED stall is exactly the precondition
  `recover_dispatcher_wedge` consumes; its board-state gate "fails CLOSED: a
  gate that cannot verify the boards lets the restart through" (docstring at
  the gate; verified present ~`:2030` region of this file). For a PERSISTENT
  per-board read failure (corrupt/locked board DB) the gate hits the same
  unreadable board, cannot verify, and a real `launchctl kickstart -k` of the
  gateway follows — each restart kills running workers, on a dispatcher that
  was correctly throttling. The 2026-10-14/15/17 false-restart incidents are
  the same class, each fixed for one specific cause; the read-error door
  remains.
- **Why this is not the module's deliberate fail-toward-alert**: the deliberate
  posture ("assume room, err toward reporting") applies to CONFIG reads
  (`_read_max_in_progress`, lines 557-575). Board DATA reads are different:
  dropping a board's running count does not merely fail to suppress — it
  actively fabricates `total_running < cap` capacity that does not exist.

## Method addendum — incident 22:37:47 (triple-saturation class)

The named incident's log window is GONE from all surviving logs
(`~/.hscc/daemon.log` has no `22:37:4*` run; `~/.hermes/logs/gateway.log*`
rotated, no hits; board `task_events` at that epoch show only heartbeats).
Status: **UNVERIFIABLE from retained evidence.** The class it names — 3 boards
spawnable, all at capacity, zero-spawn ticks — is handled correctly in
current code: trigger 1 ("all spawnable boards AT capacity = healthy, never
page", `evaluate_stall_tick` docstring :924-926) plus the A1 fleet-cap fix
(:710-723). Live confirmation of the healthy shape: `daemon.log`
`2026-12-20T20:37:12 … OK — total_running=6, spawnable=['hscc'], roomy=[]`
(capacity, not stall). Finding A is the residual door into that class.

## Clean surfaces (read and verified, no finding)

- **Fleet-wide global cap math** — wedge pass-2 `global_at_capacity`
  (`:707-735`) matches hermes `_tick_spawn_budget`
  (`kanban_db_dispatch.py:2140-2198`): board-running + other-board-running vs
  cap, spawnable budget shared across ready+review lanes.
- **Per-profile cap semantics** — hermes counts running PER BOARD
  (`kanban_db_dispatch.py:2307-2314`); `_any_assignee_under_cap` counts the
  same per board (`:327-334`). Semantics agree — no phantom-room from
  cross-board scatter, by construction, because hermes itself does not
  enforce per-profile across boards.
- **Review-lane capability gate** — `_review_dispatch_config_state` reuses the
  dispatcher's own `review_dispatch_enabled()` accessor
  (`dispatcher_wedge.py:362-398`) instead of re-reading config;
  `include_review=False` when not capable (`:296-334`). Matches the
  dispatcher's `review_rows = ... if review_dispatch_enabled() else []`.
- **Stale-claim reclaim** (`kanban_db.py:2284-2396`) — live-worker extension,
  heartbeat-staleness backstop, double owner-check under the write txn, CAS on
  `(id, claim_lock, claim_expires, worker_pid)`, failure booked through
  `_record_task_failure(outcome="reclaimed")` so the breaker can trip to
  `blocked` + `gave_up`. Operator `reclaim_task` deliberately resets the
  counter. Internally consistent.
- **Crash/GIVE-UP accounting** — `_reclaim_dead_workers` →
  `_account_crashes` → `_record_task_failure` with per-task `max_retries` >
  `failure_limit` > default precedence (documented at
  `kanban_db_dispatch.py:1358-1374`), systemic-protocol-violation trips at 1
  (`:1287`). No gap identified at read level (not exhaustively exercised).

## Coverage limits (honest scope for the waker and pause lanes)

- **orch_waker** — the supervision path was read end-to-end
  (`waker_tick`, 2621-2741): enabled-hot-reload, poll gate, GAP-C-1 fail-closed
  blind-enumeration (a waker that cannot see boards stamps `ok: False`, never a
  healthy tick), never-raise with visible failure, suppressed/paneless counts
  stamped so a dedupe that eats everything cannot read as "steady", and the
  shared-path stamp-merge (stream file == scan-state file) handled via
  `stamp_entry`. **No defect found at this layer.** The emission/dedupe core
  (`run_tick`, `gateway_already_delivered` :716, `BoardWakeClaim` :883) was
  read at helper level (identity, cursors, claim helpers) but NOT exercised —
  no claim either way, and a full emission-correctness pass is
  recommendation LEFT-1.
- **kanban_pause** — read the module contract (`resume` unblocks EXACTLY the
  cards `pause` blocked; write-side pin-conflict refusal; missing-pane
  handling). Card-set round-trip under crash-between-ops was NOT exercised —
  LEFT-2.
- The hermes dispatcher core (`dispatch_once` lane loops,
  `_lane_rows` ordering, budget split) was read at the seams used by hscc;
  it is upstream code — defects there belong upstream, and none was found at
  the seams audited.



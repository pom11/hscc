# AUDIT — node recovery paths, `install_gpu_clock_cap` empty-hosts fix, node pause route-sync

Task: t_c8abf13d (HSCC-AUDIT-2026-12). Read-only audit; no fixes in this PR.
Base: origin/main `fae6889184`. Method: code reads + pinned repros under
`hscc_daemon/tests/` in this worktree (per the 12:5x/13:1x safety directives:
injected fakes for every actor, `subprocess.Popen`/`run` blocked and asserted,
`HSCC_STATE_DIR` redirected to a temp dir, nothing touched :4000 /
~/.cache/sparkrun / ~/.hscc / launchctl).

## Scope

1. **Node recovery paths** — `hscc_daemon/recover.py` (engine-wedge recovery),
   its daemon wiring, and its interaction with node pause.
2. **`install_gpu_clock_cap`** — RT-3 t_b297394d empty-hosts defect; the
   landed fix (`changelog.d/t_b297394d.md`) — scope verification.
3. **Node pause route-sync** — PR 1026 (`18c92dd72c`, t_094756ba) — verify the
   fix holds.

## Findings

### F1 — MEDIUM, CONFIRMED (reproduced) — the engine-wedge recovery streak counts recovery TICKS, not fresh probe detections

- **Where**: `hscc_daemon/recover.py:403-404` (increment),
  `hscc_daemon/recover.py:49-54` (guard definition),
  `hscc_daemon/recover.py:377-381` (stream consumption),
  `hscc_daemon/daemon_ops.py:942-957` (60 s recovery loop).
- **Business logic (what SHOULD happen)**: `RECOVER_CONSECUTIVE_WEDGES` is
  defined as "fire only after N CONSECUTIVE **checks** report the unit
  wedged" (recover.py:17, 49-54), and each check is a probe check — the
  module states the recovery interval "Must match the engine_wedge probe
  cadence so each recovery 'check' corresponds to one probe check"
  (recover.py:63-65). A unit must therefore cross N *distinct probe
  verdicts* before anything is stopped.
- **What the code does instead**: every call of `recover_engine_wedge()`
  re-reads the latest `engine_wedge` stream (`read_state`,
  recover.py:378-381) and increments `wedge_streak` for each unit in the
  stream's `wedged` list (recover.py:403-404). Nothing compares the
  stream's `last_check` stamp against the last consumed one — a
  byte-identical, never-refreshed stream advances the streak once per
  *recovery-loop* tick. The two 60 s loops are independent threads
  (`daemon_ops.py:844` probe via `_run_supervised_periodic`,
  `daemon_ops.py:1015` recovery as a raw thread) with no 1:1 coupling, so
  an interval match is not a pairing guarantee: the same verdict can be
  consumed more than once, and a stream frozen by a probe that never
  completes its write is consumed indefinitely.
- **Repro (reproduced, in-repo, green)**:
  `hscc_daemon/tests/test_audit_recover_streak_ticks_not_detections_t_c8abf13d.py`
  — one frozen probe verdict (identical dict, `last_check` never changing),
  replayed to three recovery calls with all actors faked, produces a
  container **stop** on the third tick: one probe detection fired a
  restart without three probe checks ever happening. The second test pins
  structurally that the consumer contains no freshness comparison.
  `38 passed` alongside the existing `test_recover.py` (36), i.e. no
  existing test asserts the freshness property — nothing here is red for
  the repo today; the audit test demonstrates the counting law.
- **Production exposure (bounded, and honestly labelled)**: for the stale
  replay to matter, the probe must fail to publish a fresh stream across
  ≥2 recovery windows. `check_engine_wedge` writes on its normal and
  skip paths (health.py:7196-7211), and a dead check thread is respawned
  (`daemon_ops.py:677-703`), so a persistent frozen stream needs an
  unexpected raising tick. Once acted, the 30 min cooldown and 3-attempt
  cap (recover.py:55-61, persisted in recover.json) bound total stops at
  3 per incident, and an unreachable fleet makes container resolution
  fail-safe (`no_container_id`, recover.py:596-602 — no stop issued).
  The *counting-law violation* is CONFIRMED; the production trigger
  (probe raising mid-tick long enough) is **UNVERIFIED** — that is why
  this is MEDIUM and not higher.
- **Fix direction (not implemented here)**: consume-on-new-stamp — track
  the last `last_check` consumed per unit-key (or a module-level
  `_last_consumed_stamp`) and only advance/reset streaks when the stream
  stamp is newer. This is the same count law RT-1c pinned for the
  self-audit counters ("counters advance once per NEW stamp or daemon
  cycle").

### F2 — verified, fix HOLDS (scope-correct) — `install_gpu_clock_cap.doctor_check([])` empty-hosts defect (RT-3 t_b297394d)

- **Where**: `hscc-bootstrap/install_gpu_clock_cap.py:439-455` (fix),
  `:422-436` (`_resolve_node_hosts` → `doctor._node_hosts()`, lazy import,
  no second transport), `hscc-bootstrap/doctor.py:3173` (doctor's own row
  already passes `_node_hosts(_cluster_runner)`).
- **Business logic**: an empty-hosts caller does not know the topology and
  must not be answered "no cluster hosts resolved" — that was the RT-3
  defect. Only a genuinely unresolvable cluster may name that error.
- **Verification**: `doctor_check` at :450-451 now resolves empty hosts
  through doctor's ONE `_node_hosts()` reader before answering; the named
  error remains only at :452-455 when resolution genuinely returns
  empty. Scope check: within the repo, the only production callers pass
  resolved hosts (doctor.py:3173) or hit the fixed empty path; the CLI
  `main()` has its own resolver (`_hosts_from_detect`,
  install_notifier_mask.py:1022-1032) which reads the same
  `sparkrun cluster list` source through a different wrapper — a
  consistency note (two wrappers, one source), **not** a defect.
  `hscc-bootstrap/tests/test_install_gpu_clock_cap.py`: **33 passed**.
- **No fix-in-flight remainder found**: `changelog.d/t_b297394d.md`
  describes exactly what the code does; no other empty-hosts entry point
  into this module was found (CLI refuses cleanly, installers pass hosts).

### F3 — verified, fix HOLDS — node pause/resume route-sync (PR 1026, t_094756ba)

- **Where**: `hscc_daemon/node_pause_exec.py:1304-1402`
  (`sync_proxy_routes`), `hscc_daemon/hscc.py:1880-1907` (pause verb),
  `hscc_daemon/node_pause_exec.py:1640-1661` (resume leg),
  `:1861-1871` (daemon expiry tick reuses `resume_host`).
- **Business logic**: a pause must make the :4000 router STOP routing at
  the stopped backends; a resume must not clear the pause until the
  router routes them again; convergence is judged from the LIVE router
  (`/v1/model/info`), never from the sync command's own report.
- **Verification (all reads + green tests)**:
  1. pause verb issues `sync_proxy_routes(gone=unit_backends(units))`
     after the confirmed stop and returns rc=1 on a verified-stale table
     (hscc.py:1891-1901) — the 11-27 defect shape fails loudly;
  2. `resume_host` puts the route leg before `node_pauses.clear`
     (node_pause_exec.py:1647-1658 vs :1674-1675) — a non-converged
     table keeps the pause for the idempotent retry;
  3. `auto_resume_expired` routes through the same `resume_host`
     (:1861), so the daemon tick cannot drift from the CLI;
  4. the only production writer of `node_pauses.pause` is the verb
     (hscc.py:1848; all other call sites are tests) — no bypass writer
     skips the sync;
  5. sync failure modes are reported, never claimed: unreadable payload
     or un-readable live table ⇒ `ok=True` + explicit
     "synced, not verified" note (:1353-1379); proxy-down ⇒ ok + keeper
     owns it (:1363-1367).
  - `hscc_daemon/tests/test_proxy_resync_on_pause_t_094756ba.py` (the 13
    acceptance tests, causal fake proxy + per-alias route table) +
    `hscc_daemon/tests/test_node_pause_exec.py`: **112 passed** on this
    base.
- **Residual note — LOW, UNVERIFIED**: `unit_backends`
  (node_pause_exec.py:1292-1301) drops a unit with no port ("nothing
  provable"), so such a unit contributes nothing to `gone`/`present` and
  its pause/resume sync trivially converges. Every realistic
  serving.json/plan unit carries a port (the probe path
  health.py:7220 falls back to `serving.serving_port` only for the
  probe, not for the plan), so no reachable mis-route was demonstrated —
  recorded as an observation, not a defect.

## Non-findings checked (node-recovery interaction with pause — clean)

- Engine-wedge recovery vs a paused node: the probe's intentional-autodown
  path writes empty lists (health.py:7196-7206) so no wedge accrues;
  a stopped-by-pause unit fails transport → classified `down`, not
  `wedged` (health.py:7143-7158); recovery's relaunch is
  `cmd_cluster_up`, whose pause partition skips paused nodes via
  `paused_nodes()` (hscc-cluster/hscc.py:721-755,
  `hscc-cluster/tests/test_cluster_up_pause_skip.py`). A recovery
  `hscc cluster up` cannot walk units back onto a paused node.
- Recovery is lease-guarded against the other three repair paths
  (recover.py:457-476, `heal_lease`) — checked as present, not retested.

## Method / evidence log

- `git worktree` at origin/main `fae6889184`; branch
  `audit/node-recovery-gpu-pause-t_c8abf13d`.
- Read in full: `hscc_daemon/recover.py` (648 l), `node_pause_exec.py`
  (sync/resume/auto-resume sections), `hscc.py` pause/resume verbs,
  `install_gpu_clock_cap.py` (doctor_check + CLI), `health.py`
  `check_engine_wedge` probe body, `daemon_ops.py` loop wiring +
  `_run_supervised_periodic`.
- Runs (all under `env -u PYTHONPATH
  HSCC_STATE_DIR=<temp tmp.ieQ4KbplD9> uv run --with
  pytest,rich,pyyaml,httpx`):
  - `test_proxy_resync_on_pause_t_094756ba.py + test_node_pause_exec.py`
    → 112 passed (sparkrun fence active, 0 escapes).
  - `test_install_gpu_clock_cap.py` → 33 passed.
  - `test_recover.py + new audit repro` → 38 passed.
- The audit repro stubs `subprocess.Popen`/`subprocess.run` for the whole
  test and asserts zero spawn attempts; all cluster actors are injected
  fakes.

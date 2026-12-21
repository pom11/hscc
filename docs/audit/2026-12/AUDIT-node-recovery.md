# AUDIT — node recovery paths, `install_gpu_clock_cap` empty-hosts fix, node pause route-sync

Task: t_c8abf13d (HSCC-AUDIT-2026-12). Read-only audit; no fixes in this PR.
Base: origin/main `fae6889184`. Method: code reads + pinned repros under
`tests/` trees in this worktree (per the 12:5x/13:1x safety directives:
subprocess stubs asserted-called, HSCC_STATE_DIR redirected, nothing touches
:4000 / ~/.cache/sparkrun / ~/.hscc).

## Scope

1. **Node recovery paths** — `hscc_daemon/recover.py` and its callers.
2. **`install_gpu_clock_cap`** — RT-3 t_b297394d empty-hosts defect; the
   landed fix (`changelog.d/t_b297394d.md`) — scope verification.
3. **Node pause route-sync** — PR 1026 (`18c92dd72c`, t_094756ba) — verify the
   fix holds.

## Findings

(Filled in below as verified; each carries file:line, the business-logic
statement, repro or failing test, severity, CONFIRMED/UNVERIFIED.)

## Method / evidence log

(Commands run and files read, appended as work proceeds.)

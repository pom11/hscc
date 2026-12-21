# AUDIT — merge-queue grading / rebase / re-queue lifecycle (HSCC-AUDIT-2026-12 child, t_a104d8ee)

Date: 2026-12-21 · Auditor: backend-engineer · Mode: READ-ONLY (no fixes in this card)

## Scope

Three surfaces, per the operator ask:

1. **The 24 h drop rule** — `WAITING_MAX_AGE_S` and every path that expires a
   wait-list entry (`_waiting_max_age_s`, the expiry predicate, `_drop_waiting`).
2. **`waiting:draft` handling** — what happens to a wait-list entry classified
   `draft` across ticks, at expiry, and at the merge step (`_merge_draft_guard`).
3. **Grade-attempt branch moves** — when a grade attempt rebases and pushes the
   card branch (lease-staleness class): which orders move the branch, on which
   outcomes the branch stays moved, and every lease the queue takes.

## Method

Read code at pinned refs; every finding cites `file:line` + a business-logic
statement + a concrete repro command or failing test. Critical severity is only
claimed where a reproduced failure is shown in this doc.

SAFETY DIRECTIVE 12:5x (operator, live): every repro here runs ONLY from this
card's worktree with `HSCC_STATE_DIR` pointed at a scratch dir; any repro that
could reach `subprocess.Popen`/`run` (health.py, sparkrun, relaunch) must
monkeypatch those AND assert the stub was called — argv must never reach a real
binary. No repro touches `:4000`, `~/.cache/sparkrun`, live `~/.hscc` state, or
launchctl. Every repro file lives under this repo's `hscc_daemon/tests/` tree
(AUDIT LAW UPDATE 13:1x, reviewer).

Code under audit (pinned):
- hscc @ `b2330ebd25` (origin/main, 2026-12-21)

## Findings

(none yet — work in progress)

## Verified-clean seams

(to be filled as reading completes)

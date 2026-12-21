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

(accumulating — each finding: file:line | business logic | repro | severity | tag)

## Clean surfaces

(listed explicitly as verified)
